import os
import json
import random
import re
import contextvars
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Any

from services.gemini_client import generate_json, ANALYSIS_MODEL, SYNTHESIS_MODEL

THEMES_SCHEMA = {
    "type": "object",
    "properties": {
        "themes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "theme_id": {"type": "string"},
                    "label": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["theme_id", "label", "description"],
            },
        }
    },
    "required": ["themes"],
}

ASSIGNMENTS_SCHEMA = {
    "type": "object",
    "properties": {
        "assignments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "reviewId": {"type": "string"},
                    "theme_id": {"type": "string"},
                },
                "required": ["reviewId", "theme_id"],
            },
        }
    },
    "required": ["assignments"],
}


# A deliberately conservative, finite taxonomy for an upstream outage.
# Counts and quotes still come from actual input; this is NOT AI discovery.
_FALLBACK_TAXONOMY = [
    ("payments", "Payments and transfers", r"\b(payment|payments|deposit|deposits|withdrawal|withdrawals|transfer|transfers|upi|refund|refunds|bank account)\b"),
    ("identity", "Account verification and access", r"\b(kyc|verification|verify|verified|identity|document|documents|login|log in|otp|password|sign in)\b"),
    ("trading", "Orders and trading", r"\b(order|orders|trade|trading|buy|sell|execution|brokerage|stock|stocks)\b"),
    ("portfolio", "Portfolio and fund research", r"\b(portfolio|holdings|mutual fund|fund research|sip|investment|investments|returns)\b"),
    ("navigation", "Navigation and app usability", r"\b(navigation|navigate|layout|interface|design|usability|easy to use|difficult to use|user friendly)\b"),
    ("reliability", "App reliability and speed", r"\b(crash|crashes|crashing|slow|lag|loading|freeze|freezes|hang|bug|bugs|performance|server|update)\b"),
    ("support", "Customer support", r"\b(support|helpdesk|helpline|customer service|ticket|complaint|response from)\b"),
]


def rule_based_themes(reviews):
    """Group each review once, retaining an explicit unmatched bucket."""
    buckets = {}
    for review in reviews:
        text = str(review.get("review_text") or "").casefold()
        hits = [(key, label, len(re.findall(pattern, text))) for key, label, pattern in _FALLBACK_TAXONOMY]
        key, label, count = max(hits, key=lambda x: x[2])
        if not count:
            key, label = "unclassified", "Unclassified feedback"
        buckets.setdefault((key, label), []).append(review)

    ranked = sorted(buckets.items(), key=lambda item: -len(item[1]))
    # Keep up to five groups, with the remainder visibly marked for manual review.
    if len(ranked) > 5:
        keep = [item for item in ranked if item[0][0] != "unclassified"][:4]
        retained = {item[0] for item in keep}
        rest = [review for group, entries in ranked if group not in retained for review in entries]
        ranked = keep + [(("unclassified", "Other / manual review"), rest)]
    return [
        {
            "theme_id": "fallback_" + key,
            "label": label + " (rule-based)",
            "description": "Keyword-based grouping; AI analysis unavailable or incomplete. Review manually before prioritising.",
            "review_count": len(entries),
            "reviews": entries,
            "source": "rule_based_fallback",
        }
        for (key, label), entries in ranked if entries
    ]


class ThemeAnalyzer:
    def __init__(self, input_path: str, output_path: str):
        self.input_path = input_path
        self.output_path = output_path
        
        # Discovery needs stronger reasoning; classification is high-volume and uses the lighter model.
        self.discovery_model = SYNTHESIS_MODEL
        self.classification_model = ANALYSIS_MODEL

    def _get_balanced_sample(self, reviews: List[Dict[str, Any]], sample_size: int = 150) -> List[Dict[str, Any]]:
        if len(reviews) <= sample_size:
            return reviews
            
        # Group by rating
        by_rating = {1: [], 2: [], 3: [], 4: [], 5: []}
        for review in reviews:
            rating = review.get("rating", 0)
            if rating in by_rating:
                by_rating[rating].append(review)
                
        # Try to take an equal number from each rating bucket
        sample = []
        per_bucket = sample_size // 5
        
        for rating, bucket_reviews in by_rating.items():
            if not bucket_reviews:
                continue
            k = min(len(bucket_reviews), per_bucket)
            sample.extend(random.sample(bucket_reviews, k))
            
        # If we are short (because some buckets were small), fill randomly from remaining
        if len(sample) < sample_size:
            remaining = [r for r in reviews if r not in sample]
            k_needed = min(len(remaining), sample_size - len(sample))
            sample.extend(random.sample(remaining, k_needed))
            
        return sample

    def discover_themes(self, sample_reviews: List[Dict[str, Any]]) -> List[Dict[str, str]]:
        reviews_text = "\n".join([f"- [Rating: {r.get('rating')}] {r.get('review_text')}" for r in sample_reviews])
        
        prompt = f"""
You are an expert product analyst. Review the following mobile app feedback.
Generate exactly 3 to 5 dominant product themes strictly related to user experiences, bugs, issues, or specific features.
DO NOT use vague themes like "General Feedback" or "User Experience".
Themes must describe specific product areas (e.g., "Withdrawal Delays", "Order Execution Issues", "App Performance").

Return the output in STRICT JSON format with the following structure:
{{
  "themes": [
    {{
      "theme_id": "theme_1",
      "label": "Theme Name",
      "description": "Short description of the theme"
    }}
  ]
}}

Reviews:
{reviews_text}
"""
        response_json = generate_json(
            prompt,
            schema=THEMES_SCHEMA,
            model=self.discovery_model,
            label="theme_discovery",
        )
        themes = response_json.get("themes", [])
        if len(themes) > 5:
            themes = themes[:5]
        return themes

    def classify_reviews(self, all_reviews: List[Dict[str, Any]], themes: List[Dict[str, str]]) -> Dict[str, str]:
        """Classify in batches (to respect token limits); batches run concurrently to stay within serverless time limits."""
        batch_size = 50
        themes_context = json.dumps(themes, indent=2)
        batches = [all_reviews[i:i + batch_size] for i in range(0, len(all_reviews), batch_size)]

        def classify_batch(args):
            idx, batch = args
            reviews_list_str = json.dumps([{"reviewId": r["reviewId"], "text": r["review_text"]} for r in batch])
            prompt = f"""
Given the following list of themes:
{themes_context}

Assign EXACTLY ONE theme to each of the following reviews.
Return the output in STRICT JSON format like this:
{{
  "assignments": [
    {{"reviewId": "id_here", "theme_id": "theme_id_here"}}
  ]
}}

Reviews to classify:
{reviews_list_str}
"""
            try:
                return generate_json(prompt, schema=ASSIGNMENTS_SCHEMA, model=self.classification_model,
                                     label=f"theme_classification_{idx}").get("assignments", [])
            except Exception as e:
                print(f"Error parsing classification batch {idx}: {e}")
                return []

        review_to_theme: Dict[str, str] = {}
        if len(batches) == 1:
            results = [classify_batch((0, batches[0]))]
        else:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda a: contextvars.copy_context().run(classify_batch, a), enumerate(batches)))
        for assignments in results:
            for a in assignments:
                review_to_theme[a.get("reviewId")] = a.get("theme_id")
        return review_to_theme

    def analyze(self):
        if not os.path.exists(self.input_path):
            raise FileNotFoundError(f"Input file not found: {self.input_path}")

        with open(self.input_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            
        all_reviews = data.get("reviews", [])
        if not all_reviews:
            raise ValueError("No reviews found to analyze.")
            
        # Use AI only if all reviews have a valid assignment. Partial failures
        # must not quietly disappear from the report denominator.
        try:
            sample_reviews = self._get_balanced_sample(all_reviews, sample_size=min(150, len(all_reviews)))
            themes = self.discover_themes(sample_reviews)
            if not isinstance(themes, list):
                raise ValueError("Invalid theme list")
            themes = [t for t in themes if isinstance(t, dict) and t.get("theme_id") and t.get("label")]
            theme_ids = {t["theme_id"] for t in themes}
            if not themes or len(theme_ids) != len(themes):
                raise ValueError("Empty or duplicate theme identifiers")
            assignments = self.classify_reviews(all_reviews, themes)
            if any(assignments.get(r.get("reviewId")) not in theme_ids for r in all_reviews):
                raise ValueError("Incomplete review classification")
            grouped_themes = []
            for theme in themes:
                assigned = [r for r in all_reviews if assignments.get(r.get("reviewId")) == theme["theme_id"]]
                if assigned:
                    grouped_themes.append({
                        "theme_id": theme["theme_id"], "label": theme["label"],
                        "description": theme.get("description", ""),
                        "review_count": len(assigned), "reviews": assigned,
                        "source": "ai_classification",
                    })
        except Exception as e:
            print(f"AI theme analysis unavailable or incomplete ({type(e).__name__}); using rule-based grouping.")
            grouped_themes = rule_based_themes(all_reviews)

        output_data = {
            "theme_count": len(grouped_themes),
            "themes": grouped_themes
        }
        
        # Ensure output directory exists
        output_dir = os.path.dirname(self.output_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)

        with open(self.output_path, 'w', encoding='utf-8') as f:
            json.dump(output_data, f, indent=2, ensure_ascii=False)
            
        return len(grouped_themes), len(all_reviews)
