#!/usr/bin/env -S uv run --script
# /// script
# dependencies = ["pillow"]
# ///

"""
Convert a Paprika .paprikarecipes export into a Nextcloud Cookbook folder tree.

Output folder names will be made unique, so if you run multiple times with the
same destination folder, you will end up with multiple copies of each recipe.

This python file can be run as a standalone script on unix systems with `uv`
installed, provided it is made executable.
Alternative, run as `python paprika_to_nextcloud.py` in a python environment
with the dependencies installed.

To import the recipes to Nextcloud.
- Check your Nextcloud Cookbook settings to find your recipe folder.
- Copy the generated folder tree (or only specific subfolders) into the
  Nextcloud recipe folder.
- Wait five minutes for an automatic scan, or click "rescan" in the Cookbook.

Note that the Cookbook application treats the recipe folder as the "single
source of truth" for the recipe catalogue (after rescan):
- If you delete recipes in the folder, they will be removed from the catalogue.
- If you add or update recipes, they will be added/updated inthe catalogue.

This means that you can experiment with batch upload etc.

Typical usage:
    python paprika_to_nextcloud.py "My Recipes.paprikarecipes" ./nextcloud-recipes

Output layout:
    nextcloud-recipes/
      Recipe Name/
        recipe.json
        full.jpg          (if found)

Janus, 2026
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import re
import sys
import unicodedata
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageOps

# ---------- helpers ----------

INVALID_FILENAME_CHARS = r'<>:"/\\|?*\x00-\x1f'


def slugify_filename(name: str, max_len: int = 120) -> str:
    name = unicodedata.normalize("NFKD", name).strip()
    name = re.sub(f"[{INVALID_FILENAME_CHARS}]", "_", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = "Untitled Recipe"
    return name[:max_len].rstrip(" .")


def ensure_unique_dir(base: Path) -> Path:
    if not base.exists():
        return base
    n = 2
    while True:
        candidate = base.with_name(f"{base.name} ({n})")
        if not candidate.exists():
            return candidate
        n += 1


def minutes_to_iso8601(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        mins = int(value)
        if mins <= 0:
            return None
        return f"PT{mins}M"
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        if s.upper().startswith("PT"):
            return s
        if s.isdigit():
            return f"PT{int(s)}M"
    return None


def timestamp_to_iso8601(value: Any) -> Optional[str]:
    if value is None:
        return None
    return value.replace(" ", "T")


def text_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str):
        lines = [line.strip() for line in value.replace("\r\n", "\n").split("\n")]
        return [line for line in lines if line]
    return [str(value).strip()] if str(value).strip() else []


def instruction_steps(value: Any) -> List[Dict[str, str]]:
    if value is None:
        return []
    if isinstance(value, list):
        out = []
        for item in value:
            text = str(item).strip()
            if text:
                out.append({"@type": "HowToStep", "text": text})
        return out
    if isinstance(value, str):
        raw = value.replace("\r\n", "\n").strip()
        if not raw:
            return []
        # Split on blank lines first; if none, fall back to each non-empty line
        chunks = [c.strip() for c in re.split(r"\n\s*\n", raw) if c.strip()]
        if len(chunks) == 1:
            chunks = [line.strip() for line in raw.split("\n") if line.strip()]
        return [{"@type": "HowToStep", "text": chunk} for chunk in chunks]
    return [{"@type": "HowToStep", "text": str(value).strip()}]


def join_categories(value: Any) -> Optional[str]:
    """
    Joins a list of categories into a comma-separated string, or returns a single string.
    Needed because Paprika exports categories as lists, but Nextcloud Cookbook expects a single string.
    https://github.com/nextcloud/cookbook/issues/277
    """
    if value is None:
        return None
    # return [v for v in (str(x).strip() for x in value) if v]

    if isinstance(value, list):
        vals = [str(x).strip() for x in value if str(x).strip()]
        return ", ".join(vals) if vals else None
    s = str(value).strip()
    return s or None


def join_keywords(value: Any) -> List[str]:
    if value is None:
        return []
    return [v for v in (str(x).strip() for x in value) if v]


def pick_first(*values: Any) -> Optional[Any]:
    for v in values:
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        return v
    return None


# ---------- Paprika parsing ----------


def read_paprika_export(paprika_export: Path) -> List[Tuple[str, Dict[str, Any]]]:
    """
    Returns list of (entry_name, recipe_dict).
    Paprika bulk export is a zip file containing gzipped JSON recipe files.
    """
    recipes: List[Tuple[str, Dict[str, Any]]] = []
    with zipfile.ZipFile(paprika_export, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            if not name.lower().endswith(".paprikarecipe"):
                continue
            raw = zf.read(info)
            try:
                data = gzip.decompress(raw)
            except OSError:
                # Some exports may already be plain JSON after manual extraction
                data = raw
            try:
                recipe = json.loads(data.decode("utf-8"))
            except Exception as e:
                print(f"Skipping {name}: could not parse JSON ({e})", file=sys.stderr)
                continue
            recipes.append((name, recipe))
    return recipes


def save_photo_if_exists(recipe: Dict[str, Any], dst_folder: Path) -> bool:
    data = recipe.get("photo_data")
    if not isinstance(data, str) or not data.strip():
        return False
    img = base64.b64decode(data)
    with open(dst_folder / "full.jpg", "wb") as f:
        f.write(img)
    return True


# ---------- conversion ----------


class KeywordCategory:
    def get_category_for(self, recipe) -> Optional[str]:
        return join_categories(
            pick_first(recipe.get("categories"), recipe.get("category"))
        )


class RuleCategory:
    def __init__(self, rules):
        self.rules: List[(str, List[str])] = [
            (k, [re.compile(c, re.IGNORECASE) for c in cs]) for k, cs in rules if cs
        ]
        self.default = next((k for k, cs in rules if not cs), None)

    def get_category_for(self, recipe) -> Optional[str]:
        recipe_keywords = {
            v
            for k in ["keywords", "tags", "categories"]
            for v in recipe.get(k, [])
            if v
        }
        if not recipe_keywords:
            return self.default
        for category, keyword_regexs in self.rules:
            if any(rx.match(k) for k in recipe_keywords for rx in keyword_regexs):
                return category
        return None


def paprika_to_cookbook(
    recipe: Dict[str, Any], include_image: bool, category_policy
) -> Dict[str, Any]:
    name = str(
        pick_first(recipe.get("name"), recipe.get("title"), "Untitled Recipe")
    ).strip()

    out: Dict[str, Any] = {
        "@context": "https://schema.org/",
        "@type": "Recipe",
        "name": name,
    }

    if include_image:
        out["image"] = "full.jpg"

    description = pick_first(recipe.get("description"))
    if description:
        out["description"] = str(description).strip()

    recipe_yield = pick_first(
        recipe.get("servings"),
        recipe.get("yield"),
        recipe.get("recipeYield"),
    )
    if recipe_yield:
        out["recipeYield"] = str(recipe_yield).strip()

    prep = minutes_to_iso8601(recipe.get("prep_time"))
    cook = minutes_to_iso8601(recipe.get("cook_time"))
    total = minutes_to_iso8601(recipe.get("total_time"))

    if prep:
        out["prepTime"] = prep
    if cook:
        out["cookTime"] = cook
    if total:
        out["totalTime"] = total

    ingredients = text_list(
        pick_first(
            recipe.get("ingredients"),
            recipe.get("ingredient_list"),
            recipe.get("recipeIngredient"),
        )
    )
    if ingredients:
        out["recipeIngredient"] = ingredients

    instructions = instruction_steps(
        pick_first(
            recipe.get("directions"),
            recipe.get("instructions"),
            recipe.get("recipeInstructions"),
        )
    )
    if instructions:
        out["recipeInstructions"] = instructions

    if category := category_policy.get_category_for(recipe):
        out["recipeCategory"] = category

    cuisine = pick_first(recipe.get("cuisine"))
    if cuisine:
        out["recipeCuisine"] = str(cuisine).strip()

    keywords = join_keywords(
        [v for k in ["keywords", "tags", "categories"] for v in recipe.get(k, []) if v]
    )
    if keywords:
        out["keywords"] = keywords

    author = pick_first(recipe.get("author"), recipe.get("source"))
    if author:
        out["author"] = {"@type": "Person", "name": str(author).strip()}

    source_url = pick_first(recipe.get("source_url"), recipe.get("url"))
    if source_url:
        out["mainEntityOfPage"] = str(source_url).strip()

    notes = pick_first(recipe.get("notes"), recipe.get("nutritional_info"))
    if notes:
        out["comment"] = str(notes).strip()

    if created := timestamp_to_iso8601(recipe.get("created")):
        out["dateCreated"] = created

    return out


def convert_all(
    paprika_export: Path,
    output_dir: Path,
    category_policy,
    write_paprika_json=False,
) -> None:
    recipes = read_paprika_export(paprika_export)
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"Found {len(recipes)} recipes")

    converted = 0
    with_images = 0

    for entry_name, recipe in recipes:
        recipe_name = str(
            pick_first(recipe.get("name"), recipe.get("title"), Path(entry_name).stem)
        ).strip()
        folder_name = slugify_filename(recipe_name)
        recipe_dir = ensure_unique_dir(output_dir / folder_name)
        recipe_dir.mkdir(parents=True, exist_ok=False)

        include_image = save_photo_if_exists(recipe, recipe_dir)
        with_images += 1 if include_image else 0
        cookbook_recipe = paprika_to_cookbook(
            recipe, include_image=include_image, category_policy=category_policy
        )

        with open(recipe_dir / "recipe.json", "w", encoding="utf-8") as f:
            json.dump(cookbook_recipe, f, ensure_ascii=False, indent=2)

        if write_paprika_json:
            del recipe["photo_data"]
            with open(recipe_dir / "paprika.json", "w", encoding="utf-8") as f:
                json.dump(recipe, f, ensure_ascii=False, indent=2)

        converted += 1
        category = cookbook_recipe.get("recipeCategory")
        print(
            f"Converted: {recipe_name}"
            + (" [image]" if include_image else "")
            + (f"Category: {category}" if category else "")
        )

    print(
        f"\nDone. Converted {converted} recipes, including {with_images} with images."
    )


# ---------- CLI application ----------


def parse_args(argv) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("paprika_export", help="Path to .paprikarecipes file")
    p.add_argument("output_dir", help="Destination directory for recipe tree")
    p.add_argument(
        "--write-paprika-json",
        "-p",
        action="store_true",
        default=False,
        help="Write the full paprika json files (without photo data) next to \
              recipes for debug. Must be deleted before upload to Nextcloud.",
    )
    p.add_argument(
        "--category-rules-file",
        help="Path to JSON file with category rules. List of pairs: category name, "
        "list of keyword regexes. First pair with a matching regex will be applied."
        "If a pair with empty regex list is included, it will match all recipes with no keywords.",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args(sys.argv)

    paprika_export = Path(args.paprika_export).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()
    if rf := args.category_rules_file:
        rf = Path(rf).expanduser().resolve()
        with rf.open("r", encoding="utf-8") as fp:
            category_rules = json.load(fp)
        category_policy = RuleCategory(category_rules)
    else:
        category_policy = KeywordCategory()

    if not paprika_export.exists():
        raise SystemExit(f"Paprika export not found: {paprika_export}")

    convert_all(
        paprika_export=paprika_export,
        output_dir=output_dir,
        write_paprika_json=args.write_paprika_json,
        category_policy=category_policy,
    )


if __name__ == "__main__":
    main()
