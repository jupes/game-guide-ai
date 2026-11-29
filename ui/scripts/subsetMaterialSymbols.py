# /// script
# requires-python = "==3.12.*"
# dependencies = ["brotli==1.2.1", "fonttools==4.60.1"]
# ///
"""Build the self-hosted Aetheril icon font from the locked Fontsource package.

Run with `uv run ui/scripts/subsetMaterialSymbols.py` after installing the UI.
CI uses `--check` to catch icon changes that need a new subset.
"""

import argparse
import io
import json
import re
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont

UI = Path(__file__).resolve().parents[1]
SOURCE = (
    UI / "node_modules/@fontsource-variable/material-symbols-rounded/files/"
    "material-symbols-rounded-latin-fill-normal.woff2"
)
OUTPUT = UI / "src/ds/tokens/aetheril-symbols.woff2"
SYMBOL_NAMES = UI / "src/ds/tokens/aetheril-symbols.json"
LICENSE = UI / "public/licenses/aetheril-symbols-OFL.txt"
ICON_SOURCES = (
    UI.parent / "contracts/workbench/v1/registry.json",
    UI.parent / "service/campaign_summary_store.py",
    UI.parent / "service/card_generation.py",
)
WORD = re.compile(r"\b[a-z0-9_]+\b")
FAMILY_NAMES = {
    1: "Aetheril Symbols",
    3: "Aetheril Symbols Regular",
    4: "Aetheril Symbols Regular",
    6: "AetherilSymbols-Regular",
    16: "Aetheril Symbols",
}


def generate() -> tuple[bytes, list[str]]:
    # Match conservatively across UI sources and the server's icon catalogs.
    # The font's own ligature table determines which tokens name real symbols.
    words = {word for path in ICON_SOURCES for word in WORD.findall(path.read_text(encoding="utf-8"))}
    for path in (UI / "src").rglob("*"):
        if path.suffix in {".ts", ".tsx", ".css"} and path.is_file():
            words.update(WORD.findall(path.read_text(encoding="utf-8")))

    with TTFont(SOURCE, recalcTimestamp=False) as font:
        ascii_chars = {glyph: chr(code) for code, glyph in font.getBestCmap().items() if 32 <= code < 127}
        retained: dict[str, str] = {}
        variants: list[tuple[str, str]] = []
        for lookup in font["GSUB"].table.LookupList.Lookup:
            for table in lookup.SubTable:
                ligature_table = getattr(table, "ExtSubTable", table)
                variants.extend(getattr(ligature_table, "mapping", {}).items())
                for first, choices in getattr(ligature_table, "ligatures", {}).items():
                    for choice in choices:
                        name = "".join(ascii_chars[glyph] for glyph in (first, *choice.Component))
                        if name in words:
                            retained[name] = choice.LigGlyph

        options = subset.Options()
        # Letter glyphs form every icon name. Automatic layout closure would
        # pull most of the unused symbols back in through those letters.
        options.layout_closure = False
        options.layout_features = ["*"]
        builder = subset.Subsetter(options=options)
        # Filled symbols can substitute a separate glyph at the FILL axis limit.
        glyphs = set(retained.values())
        glyphs |= {alternate for glyph, alternate in variants if glyph in glyphs}
        builder.populate(glyphs=glyphs, unicodes={ord(char) for name in retained for char in name} | {32})
        builder.subset(font)

        names = font["name"]
        for record in names.names:
            if record.nameID in FAMILY_NAMES:
                record.string = FAMILY_NAMES[record.nameID]
        names.setName("SIL Open Font License, Version 1.1.", 13, 3, 1, 0x409)
        names.setName("https://openfontlicense.org/open-font-license-official-text/", 14, 3, 1, 0x409)
        buffer = io.BytesIO()
        font.save(buffer)
    return buffer.getvalue(), sorted(retained)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="compare the checked-in WOFF2 without writing")
    args = parser.parse_args()
    font, names = generate()
    manifest = json.dumps(names, ensure_ascii=True, indent=2) + "\n"
    license_text = (SOURCE.parent.parent / "LICENSE").read_text(encoding="utf-8")
    if args.check:
        font_matches = OUTPUT.is_file() and OUTPUT.read_bytes() == font
        license_matches = LICENSE.is_file() and LICENSE.read_text(encoding="utf-8") == license_text
        names_match = SYMBOL_NAMES.is_file() and SYMBOL_NAMES.read_text(encoding="utf-8") == manifest
        if not (font_matches and license_matches and names_match):
            raise SystemExit("Icon font files are out of date. Run uv run ui/scripts/subsetMaterialSymbols.py.")
    else:
        OUTPUT.write_bytes(font)
        SYMBOL_NAMES.write_text(manifest, encoding="utf-8", newline="\n")
        LICENSE.parent.mkdir(parents=True, exist_ok=True)
        LICENSE.write_text(license_text, encoding="utf-8", newline="\n")
    print(f"Aetheril Symbols: {len(names)} ligatures, {len(font):,} bytes")


if __name__ == "__main__":
    main()
