import os
import json
from typing import List, Dict, Any

from services.gemini_client import generate_json, SYNTHESIS_MODEL, LLMError, ANALYSIS_MODEL

QUOTES_SCHEMA = {
    "type": "object",
    "properties": {"quotes": {"type": "array", "items": {"type": "string"}}},
    "required": ["quotes"],
}

ACTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "action_ideas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"title": {"type": "string"}, "rationale": {"type": "string"}},
                "required": ["title", "rationale"],
            },
        }
    },
    "required": ["action_ideas"],
}

class InsightGenerator:
    def __init__(self, input_path: str, output_path: str):
        self.input_path = input_path
        self.output_path = output_path
        
        self.model = SYNTHESIS_MODEL

    def select_quotes_for_theme(self, theme_label: str, theme_description: str, reviews: List[Dict[str, Any]]) -> List[str]:
        if not reviews:
            return []
            
        # Deterministic excerpts avoid one remote model call per theme.
        # Select actual short reviews, not paraphrases or synthetic quotes.
        samples = []
        for review in reviews[:30]:
            text = review.get("review_text")
            if isinstance(text, str) and text.strip() and text not in samples:
                samples.append(text)
        samples.sort(key=lambda text: (not (5 <= len(text.split()) <= 30), abs(len(text.split()) - 14)))
        return samples[:2]

    def generate_action_ideas(self, themes_with_quotes: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        themes_context = json.dumps([{**t, "quotes": [q[:600] for q in t.get("quotes", [])]} for t in themes_with_quotes], ensure_ascii=False, indent=2)
        
        prompt = f"""
Given the following themes and representative user quotes:
{themes_context}

Task:
Generate EXACTLY 3 actionable product ideas.
Each action idea must:
- Address real user problems seen in these themes.
- Be specific and practical.
- Include a one-line rationale explaining why based on the user feedback.

Return the output in STRICT JSON format like this:
{{
  "action_ideas": [
    {{
      "title": "Action idea title here",
      "rationale": "One line rationale here"
    }}
  ]
}}
"""
        try:
            response_json = generate_json(
                prompt, schema=ACTIONS_SCHEMA, model=ANALYSIS_MODEL, temperature=0.2, label="action_generation"
            )
            ideas = response_json.get("action_ideas", [])
            validated = []
            seen = set()
            for idea in ideas:
                if not isinstance(idea, dict):
                    continue
                title = str(idea.get("title") or "").strip()
                rationale = str(idea.get("rationale") or "").strip()
                if title and rationale and title.casefold() not in seen:
                    seen.add(title.casefold())
                    validated.append({"title": title, "rationale": rationale, "source": "ai_synthesis"})
            if validated:
                return validated[:3]
        except Exception as e:
            print(f"Error generating action ideas: {type(e).__name__}")

        # When synthesis is unavailable, explicitly labelled investigation tasks
        # preserve useful evidence without pretending AI recommendations succeeded.
        fallback = []
        for theme in sorted(themes_with_quotes, key=lambda t: t.get("review_count", 0), reverse=True):
            label = str(theme.get("label") or "").strip()
            count = theme.get("review_count", 0)
            if not label or not count:
                continue
            fallback.append({
                "title": f"Investigate reported feedback: {label}",
                "rationale": f"{count} reviews assigned to this theme. Validate the issue, affected journey and reproducibility before prioritizing a product change.",
                "source": "evidence_based_fallback",
            })
            if len(fallback) == 3:
                break
        if not fallback:
            raise LLMError("Action synthesis unavailable and no review-backed themes to support a fallback.")
        return fallback

    def generate(self):
        if not os.path.exists(self.input_path):
            raise FileNotFoundError(f"Input file not found: {self.input_path}")

        with open(self.input_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            
        themes_input = data.get("themes", [])
        if not themes_input:
            raise ValueError("No themes found to generate insights.")

        final_themes = []
        
        print(f"Selecting quotes for {len(themes_input)} themes...")
        for t in themes_input:
            theme_id = t.get("theme_id")
            label = t.get("label")
            description = t.get("description", "")
            reviews = t.get("reviews", [])
            
            quotes = self.select_quotes_for_theme(label, description, reviews)
            
            final_themes.append({
                "theme_id": theme_id,
                "label": label,
                "description": description,
                "review_count": len(reviews),
                "quotes": quotes,
                "quote_source": "verbatim_review_selection",
                "source": t.get("source", "unspecified")
            })
            
        print("Generating action ideas...")
        action_ideas = self.generate_action_ideas(final_themes)
        
        output_data = {
            "themes": final_themes,
            "action_ideas": action_ideas
        }
        
        # Ensure output directory exists
        output_dir = os.path.dirname(self.output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)

        with open(self.output_path, 'w', encoding='utf-8') as f:
            json.dump(output_data, f, indent=2, ensure_ascii=False)
            
        return output_data
