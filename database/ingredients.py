# MedPharm ERP - Medical & Pharmaceutical Management System
# Copyright (C) 2026 Enlightec Ltd. (www.enlightec.com)
# Author: Robert Andrew Stillwell
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
MedPharm ERP - active ingredients of a medication, from its generic name.

Drug-interaction rules (medication_interactions) are written once, between
two hand-curated medication rows. The same drug is in the catalogue many
more times: other strengths and brands of the curated set (Prilosec 20 mg
and Omeprazole 20 mg, Norvasc 10 mg and Amlodipine 5 mg) and, after the
FDA NDC Directory is loaded, every manufacturer's package of it. Matching
rules on row ids alone left all those copies without a single warning.

:func:`ingredient_key` reduces a generic name to its active ingredients
("Warfarin Sodium" -> {"warfarin"}, "Amphetamine Aspartate, Dextroamphetamine
Sulfate" -> {"amphetamine", "dextroamphetamine"}), so a rule written for one
row applies to every row that shares an ingredient with it. Two products
that share any active ingredient match: a missed interaction warning is
worse than an extra one.
"""

from __future__ import annotations

import re
from functools import lru_cache

# Salt, ester and hydrate words that follow the active moiety in a generic
# name. Dropping them makes "Metoprolol Tartrate" and "Metoprolol Succinate"
# the same ingredient, which is what an interaction check needs.
_SALT_WORDS = frozenset("""
    acetate anhydrous aspartate besylate bitartrate bromide calcium carbonate
    chloride citrate dihydrate dipropionate disodium fumarate gluconate
    hcl hemifumarate hemihydrate hyclate hydrobromide hydrochloride lactate
    magnesium maleate mesylate monohydrate monosodium nitrate oxalate
    phosphate potassium propionate saccharate sodium succinate sulfate
    tartrate trihydrate xinafoate
""".split())

# Release-mechanism and dosage words that are not ingredients.
_FORM_WORDS = frozenset("""
    cr delayed dr er extended immediate ir la modified odt release sr xl xr
    tablet tablets capsule capsules oral injection solution suspension
""".split())

# Separators between ingredients of a combination product.
_SPLIT = re.compile(r"\s*(?:/|,|;|\+|\band\b|\bwith\b)\s*", re.IGNORECASE)
_WORD = re.compile(r"[a-z][a-z0-9]*")

# Different names for one active moiety (Depakote's divalproex is valproate).
_SAME_MOIETY = {
    "divalproex": "valproate", "valproic acid": "valproate",
    "valproate": "valproate", "paracetamol": "acetaminophen",
    "salbutamol": "albuterol", "levalbuterol": "albuterol",
}


def _component(text: str) -> str:
    words = _WORD.findall(text.lower())
    kept = [w for w in words if w not in _SALT_WORDS and w not in _FORM_WORDS]
    if not kept:
        # "Potassium Chloride", "Sodium Bicarbonate": the salt IS the drug.
        kept = [w for w in words if w not in _FORM_WORDS]
    name = " ".join(kept)
    return _SAME_MOIETY.get(name, name)


@lru_cache(maxsize=65536)
def ingredient_key(generic_name: str | None) -> frozenset[str]:
    """The active ingredients named in `generic_name`, salts and release
    words removed. Empty when the name is blank."""
    if not generic_name:
        return frozenset()
    # "Levothyroxine (100mcg)": drop anything in brackets.
    name = re.sub(r"\([^)]*\)", " ", generic_name)
    parts = {_component(p) for p in _SPLIT.split(name)}
    parts.discard("")
    return frozenset(parts)


def shares_ingredient(a: frozenset[str], b: frozenset[str]) -> bool:
    return bool(a and b and not a.isdisjoint(b))
