import os
import json
import re
from datetime import datetime


class PulseGenerator:
    def __init__(self, theme_map_path: str, insights_path: str, output_md_path: str, output_txt_path: str):
        self.theme_map_path = theme_map_path
        self.insights_path = insights_path
        self.output_md_path = output_md_path
        self.output_txt_path = output_txt_path

    def strip_markdown(self, text: str) -> str:
        # Simple markdown to text conversion
        text = re.sub(r'\*\*(.*?)\*\*', r'\1', text) # Bold
        text = re.sub(r'_(.*?)_', r'\1', text) # Italics
        text = re.sub(r'^#+\s+', '', text, flags=re.MULTILINE) # Headers
        text = re.sub(r'^>\s+', '  ', text, flags=re.MULTILINE) # Blockquotes
        text = re.sub(r'^\*\s+', '- ', text, flags=re.MULTILINE) # Unordered lists
        return text.strip()

    def generate(self):
        if not os.path.exists(self.theme_map_path):
            raise FileNotFoundError(f"Missing {self.theme_map_path}")
        if not os.path.exists(self.insights_path):
            raise FileNotFoundError(f"Missing {self.insights_path}")

        with open(self.theme_map_path, 'r', encoding='utf-8') as f:
            theme_map = json.load(f)
            
        with open(self.insights_path, 'r', encoding='utf-8') as f:
            insights = json.load(f)

        # Merge insights and counts
        total_reviews = 0
        theme_counts = {}
        for t in theme_map.get("themes", []):
            theme_counts[t["theme_id"]] = t.get("review_count", 0)
            total_reviews += t.get("review_count", 0)

        theme_details = []
        for t in insights.get("themes", []):
            t_id = t["theme_id"]
            count = theme_counts.get(t_id, 0)
            label = t["label"]
            quotes = t.get("quotes", [])
            theme_details.append({
                "label": label,
                "count": count,
                "quotes": quotes
            })
            
        action_ideas = insights.get("action_ideas", [])

        # Format validated upstream evidence deterministically. A second model
        # must not rewrite verbatim quotes, invent counts, or hide fallback provenance.
        date_str = datetime.now().strftime("%Y-%m-%d")

        def short(value, words):
            value = " ".join(str(value or "").split())
            parts = value.split()
            return " ".join(parts[:words]) + ("…" if len(parts) > words else "")

        def escape(value):
            return re.sub(r"([\\\x60*_{}\[\]<>])", r"\\\1", str(value))

        lines = [
            "# Groww Mutual Fund — Weekly Review Pulse",
            "",
            f"Week Ending: {date_str}",
            f"Reviews Analysed: {total_reviews}",
            "",
            "## Top Themes",
            "",
        ]
        for theme in sorted(theme_details, key=lambda t: t["count"], reverse=True)[:5]:
            lines.append(f"**{escape(short(theme['label'], 8))}** — {theme['count']} mentions")
            quotes = [q for q in theme.get("quotes", []) if isinstance(q, str) and q.strip() and len(q.split()) <= 12 and "\n" not in q]
            if quotes:
                lines.append(f'> "{escape(quotes[0])}"')
            lines.append("")
        lines.extend(["## Product Action Ideas", ""])
        for i, idea in enumerate(action_ideas[:3], 1):
            fallback = idea.get("source") == "evidence_based_fallback"
            prefix = "[Manual validation] " if fallback else "[Proposed] "
            # A compact report is a summary; full rationales remain in the insights view.
            title = short(idea.get("title"), 10)
            rationale = short(idea.get("rationale"), 15)
            lines.append(f"{i}. **{prefix}{escape(title)}** — {escape(rationale)}")
        if not action_ideas:
            lines.append("No supported action ideas available.")
        lines.extend(["", "Review evidence and validate proposals before implementation."])
        md_content = "\n".join(lines)
        
        # Generate txt version
        txt_content = self.strip_markdown(md_content)

        # Save files
        output_dir = os.path.dirname(self.output_md_path)
        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
            
        with open(self.output_md_path, 'w', encoding='utf-8') as f:
            f.write(md_content)
            
        with open(self.output_txt_path, 'w', encoding='utf-8') as f:
            f.write(txt_content)

        return md_content, txt_content

