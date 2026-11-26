"""AtomForge: the web interface for the frozen v1.0 agent and the validator (runs locally).

  cd lammps-agent && source .venv/bin/activate
  pip install -r web/requirements.txt           # once
  ./web/run.sh [violet]                         # opens http://localhost:8501

Generation calls the frozen agent (agents/loop.py AgentSystem) and the validator, unchanged. The request
assistant (web/assistant.py) is an interface helper that turns a loose request into an explicit one; the agent
then builds from that text. ANTHROPIC_API_KEY must be set in the terminal; offline mode replays saved runs
(runs/requests/) and saved assistant analyses (runs/assistant/) and needs no internet.
"""
from __future__ import annotations

import copy
import csv
import datetime as _dt
import difflib
import glob
import html as _html
import json
import os
import re
import statistics
import sys
import threading
import time

import streamlit as st
import streamlit.components.v1 as components

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# A hosted copy has no folders beside the repository (CEMENT_MINERALS, INTERFACE_FF_1_5) and does not ship them. The website
# needs only two facts from them, kept in web/hosted_data/hosted_facts.json: the mineral model names (no structures) and
# the .frc atom-type -> element column (no force-field parameters). Used only when the folders are missing.
_HOSTED_FACTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hosted_data", "hosted_facts.json")
HOSTED_FACTS = None
if not os.path.isdir(os.path.join(os.path.dirname(ROOT), "CEMENT_MINERALS")) and os.path.exists(_HOSTED_FACTS):
    HOSTED_FACTS = json.load(open(_HOSTED_FACTS))
    import tools.facts as _tf  # noqa: E402
    _tf.cement_models = lambda: list(HOSTED_FACTS["cement_models"])
    import validator.config as _vc  # noqa: E402
    _frc_orig = _vc._frc_elements

    def _frc_hosted(path):          # the configs name ../INTERFACE_FF_1_5/FORCE_FIELDS/*.frc beside the repository
        if not os.path.exists(path):
            table = HOSTED_FACTS["frc_elements"].get(os.path.basename(path))
            if table is not None:
                return dict(table)
        return _frc_orig(path)
    _vc._frc_elements = _frc_hosted
from agents.baseline import MODEL, to_builder_spec  # noqa: E402
from agents.loop import AgentSystem, declared_config_for  # noqa: E402
from eval.analyse import spec_diff  # noqa: E402
from validator import load_config, validate  # noqa: E402
from validator.registry import config_for  # noqa: E402
import assistant as A  # noqa: E402
if HOSTED_FACTS:
    from builders.minerals import KNOWN_DEFECTIVE as _KNOWN_DEFECTIVE  # noqa: E402

    def _catalogue_hosted() -> list:  # same result as A.mineral_catalogue(), from the model names in hosted_facts.json
        out = []
        for name in HOSTED_FACTS["cement_models"]:
            ffs = [ff for ff in ("pcff", "cvff")
                   if os.path.exists(os.path.join(ROOT, "data", "reference", "minerals", f"{name}_{ff}.data"))]
            if name not in _KNOWN_DEFECTIVE and ffs:
                out.append({"name": name, "surface": "surface" in name, "ffs": ffs})
        return out
    A.mineral_catalogue = _catalogue_hosted
import urllib.parse  # noqa: E402
import learn  # noqa: E402
import viewer  # noqa: E402
import shutil  # noqa: E402
import yaml  # noqa: E402


def _lammps_available() -> bool:
    """True when the LAMMPS executable named in config.yaml is on PATH (Tier 3 needs it; a hosted copy may not have it)."""
    try:
        exe = (yaml.safe_load(open(os.path.join(ROOT, "config.yaml"))) or {}).get("lammps", {}).get("executable", "lmp_serial")
    except Exception:
        exe = "lmp_serial"
    return shutil.which(exe) is not None


LAMMPS_OK = _lammps_available()

st.set_page_config(page_title="AtomForge", page_icon="⚛️", layout="wide", initial_sidebar_state="collapsed")

EXAMPLES = [     # (title, description, illustration in web/assets/examples, request text)
    ("MPEG-type PCE", "Methacrylic backbone of 20 units, about 25 % MPEG side chains of 45 EO, Na⁺", "mpeg_pce",
     "I need a data file for a typical MPEG-type PCE in PCFF. Methacrylic acid backbone, 20 units in "
     "total with about 25% of them carrying MPEG side chains of 45 EO, methoxy capped, random order, neutralised with sodium."),
    ("C3S supercell", "Tricalcium silicate unit cell as a 2 × 2 × 2 supercell, CVFF-INTERFACE", "c3s_supercell",
     "Give me a 2x2x2 supercell of the tricalcium silicate (C3S) unit cell in CVFF-INTERFACE."),
    ("PCE on a C3S surface", "Short APEG–maleic PCE lying flat on hydroxylated C3S (040)", "pce_on_c3s",
     "Can you put a short APEG-type PCE on the hydroxylated C3S (040) surface? Something like 4 "
     "maleic acid units alternating with 4 APEG units of 10 EO, sodium counterions, lying flat about 3 Angstrom above "
     "the surface, PCFF, 2x2 surface cells."),
    ("Three HPEG chains", "12 acrylic acid and 6 HPEG side chains of 23 EO per chain, Ca²⁺", "three_hpeg",
     "Three HPEG chains, each with 12 acrylic acid units (all deprotonated) and 6 HPEG side chains "
     "of 23 EO units, random sequence, calcium counter-ions, PCFF-INTERFACE."),
    ("A loosely worded request", "An informal APEG–maleic request: try it with the assistant", "apeg_maleic",
     "short APEG superplasticizer, maybe 6 maleic and 6 APEG units with 10 EO each, sodium, pcff"),
]
PLACEHOLDER = ("Build a PCE superplasticizer using PCFF-INTERFACE with 20 acrylic acid backbone units, 5 MPEG side "
               "chains of 45 EO units, random sequence and sodium counter-ions.")
CHECK_FILES = [
    ("Two atoms 0.3 Å apart", "c3s_unit_cell_minimized_pcff__FM17__atom_moved_onto_another.data",
     "An oxygen atom moved almost on top of a calcium atom."),
    ("Masses swapped between elements", "c3s_unit_cell_minimized_pcff__FM15__masses_values_permuted.data",
     "The Masses section is shuffled: calcium carries silicon's mass, and so on."),
    ("Bonds removed, header edited to match", "c3s_unit_cell_minimized_pcff__FM04__drop_bond_header_adjusted.data",
     "Two Si–O bonds are deleted and the bond count lowered, so the file still looks consistent."),
    ("Box tilt line missing", "c3s_unit_cell_minimized_pcff__FM10__tilt_line_dropped.data",
     "The triclinic tilt line is gone, so the crystal is read in the wrong cell."),
    ("Correct file: C3S unit cell", "c3s_unit_cell_minimized_pcff.data",
     "The published INTERFACE FF model, as built by this project."),
]
LAMMPS_ALONE = {"Silent": ("Runs", "No error and no warning: the problem goes unnoticed."),
                "Warn": ("Runs, with a warning", "Only a warning that is easy to miss."),
                "Loud": ("Stops", "LAMMPS stops with an error."),
                "Loud@run": ("Stops when run", "LAMMPS stops once the simulation starts.")}
CONFIG_NAMES = {"interface_pcff_pce.yaml": "PCE · PCFF-INTERFACE", "interface_cvff_pce.yaml": "PCE · CVFF-INTERFACE",
                "interface_pcff_minerals.yaml": "Cement mineral · PCFF-INTERFACE",
                "interface_cvff_minerals.yaml": "Cement mineral · CVFF-INTERFACE",
                "interface_pcff_composite.yaml": "PCE on a mineral surface · PCFF-INTERFACE",
                "interface_cvff_composite.yaml": "PCE on a mineral surface · CVFF-INTERFACE",
                "interface_pcff_tobermorite.yaml": "Tobermorite · PCFF-INTERFACE",
                "emc_pcff_real_full.yaml": "EMC-built PCE · PCFF (real units)",
                "interface_pcff_fixture.yaml": "Synthetic tobermorite test fixtures"}
TIERS = [(0, "Readability", "Header, sections, numbers and columns can be parsed"),
         (1, "Structural consistency", "Counts, unique IDs, topology references, coefficients"),
         (2, "Physical plausibility", "Charge, overlaps, bond lengths, density, cell"),
         (3, "LAMMPS compatibility", "read_data and run 0 with the full force field")]
SOURCES = {"stated": ("You specified", "src-stated"), "inferred": ("AI inferred · check", "src-inferred"),
           "default": ("Builder default", "src-default"), "edited": ("You edited", "src-edited"),
           None: ("Not reported", "src-none")}

DARK_STATUS = {"ok": "#34d399", "bad": "#f87171", "warn": "#fbbf24", "ins": "#a7f3d0", "del": "#fecaca", "stated": "#93c5fd"}
PALETTES = {     # design tokens; the base Streamlit theme is in .streamlit/config.toml (or --theme.* flags in run.sh)
    "navy": {"bg": "#0a0e16", "surface": "#111827", "surface2": "#0d1320", "raised": "#162033", "border": "#1f2a3d",
             "border2": "#2a3852", "accent": "#38bdf8", "accent2": "#3b82f6", "text": "#e6edf7", "muted": "#8b9bb4",
             "faint": "#5d6b84", "viewer": "#0b111c", "stage": "#0a0e16", "stage_card": "#111827",
             "grad1": "#7dd3fc", "grad2": "#818cf8", **DARK_STATUS},
    "violet": {"bg": "#0d0a16", "surface": "#161127", "surface2": "#110d20", "raised": "#1e1733", "border": "#2a2140",
               "border2": "#3a2f57", "accent": "#a78bfa", "accent2": "#7c5ce6", "text": "#efeaff", "muted": "#a99cc8",
               "faint": "#6f6390", "viewer": "#100c1c", "stage": "#0d0a16", "stage_card": "#161127",
               "grad1": "#c4b5fd", "grad2": "#f0abfc", **DARK_STATUS},
    # light mode: light page and cards; 3D views keep a dark stage (white H atoms and the box stay visible)
    "light": {"bg": "#f5f7fb", "surface": "#ffffff", "surface2": "#f0f3f8", "raised": "#e6ebf3", "border": "#dde3ec",
              "border2": "#c5cfdd", "accent": "#0284c7", "accent2": "#2563eb", "text": "#0f172a", "muted": "#475569",
              "faint": "#64748b", "viewer": "#0b111c", "stage": "#0b1220", "stage_card": "#111a2b",
              "grad1": "#0284c7", "grad2": "#4f46e5", "ok": "#059669", "bad": "#dc2626", "warn": "#b45309",
              "ins": "#065f46", "del": "#991b1b", "stated": "#1d4ed8"},
}
THEME_KEYS = ("base", "primaryColor", "backgroundColor", "secondaryBackgroundColor", "textColor")


@st.cache_resource
def startup_theme() -> dict:
    """The theme Streamlit was started with (config.toml or run.sh flags), restored when switching back to dark."""
    from streamlit import config as _cfg
    return {k: _cfg.get_option(f"theme.{k}") for k in THEME_KEYS}


def apply_theme(mode: str):
    """Set Streamlit's own theme (buttons, inputs, menus) to match; it is re-read on every run of the script."""
    from streamlit import config as _cfg
    vals = startup_theme() if mode == "Dark" else {
        "base": "light", "primaryColor": PALETTES["light"]["accent"], "backgroundColor": PALETTES["light"]["bg"],
        "secondaryBackgroundColor": PALETTES["light"]["surface2"], "textColor": PALETTES["light"]["text"]}
    changed = False
    for k in THEME_KEYS:
        if _cfg.get_option(f"theme.{k}") != vals[k]:
            _cfg.set_option(f"theme.{k}", vals[k], where_defined="AtomForge appearance setting")
            changed = True
    if changed:            # Streamlit sent this run's theme before the change: run again so its widgets follow at once
        st.rerun()


def theme_changed():
    S_ = st.session_state
    if S_.get("theme_choice") is None:              # clicking the selected option again deselects it: keep it
        S_["theme_choice"] = S_.get("theme_last", "Dark")
    S_["theme_last"] = S_["theme_choice"]


# light/dark: a new session starts in the mode the server is currently in (so a reload keeps the choice)
from streamlit import config as _stconfig  # noqa: E402
startup_theme()                                   # record the startup theme before anything changes it
st.session_state.setdefault("theme_choice", "Light" if _stconfig.get_option("theme.base") == "light" else "Dark")
st.session_state.setdefault("theme_last", st.session_state["theme_choice"])
MODE = st.session_state["theme_choice"] or "Dark"
apply_theme(MODE)
P = PALETTES["light"] if MODE == "Light" else \
    PALETTES.get(st.query_params.get("palette") or os.environ.get("APP_PALETTE", "navy"), PALETTES["navy"])
OK, BAD, WARN = P["ok"], P["bad"], P["warn"]

st.markdown(f"""<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap');
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"], [data-testid="stSidebarCollapsedControl"] {{display:none !important;}}
header[data-testid="stHeader"] {{display: none !important;}}
.stApp {{background: {P['bg']};}}
.block-container {{padding-top: 1.4rem; padding-bottom: 3rem; max-width: 1440px;}}
html, body, .stApp, .stMarkdown, button, input, textarea, select {{font-family: "Inter", -apple-system, "Segoe UI", Roboto, sans-serif;}}
code, .mono {{font-family: "JetBrains Mono", ui-monospace, Menlo, monospace;}}
h1, h2, h3, h4 {{letter-spacing: -.015em;}}
/* brand + navigation */
.brand {{display:flex; align-items:center; gap:.7rem;}}
.brand .name {{font-size:1.32rem; font-weight:700; color:{P['text']}; letter-spacing:-.02em; line-height:1.1;}}
.brand .tag {{font-size:.8rem; color:{P['muted']};}}
.pill {{display:inline-flex; align-items:center; gap:.4rem; padding:.28rem .7rem; border-radius:999px; font-size:.78rem;
       border:1px solid {P['border']}; background:{P['surface2']}; color:{P['muted']}; white-space:nowrap;}}
.pill i {{width:.5rem; height:.5rem; border-radius:50%; display:inline-block;}}
div[data-testid="stSegmentedControl"] button p, [data-testid="stButtonGroup"] button p {{font-size:.92rem; font-weight:550;}}
.rule {{height:1px; background:{P['border']}; margin:.7rem 0 1.4rem 0;}}
/* hero */
.hero h1 {{font-size:2.05rem; font-weight:700; margin:0 0 .45rem 0; color:{P['text']}; line-height:1.15;}}
.hero h1 span {{color:{P['accent']};}}
.hero p {{color:{P['muted']}; font-size:1rem; line-height:1.6; margin:0; max-width:860px;}}
/* journey */
.journey {{display:flex; gap:.35rem; margin:1.2rem 0 1.1rem 0; flex-wrap:wrap;}}
.journey .j {{display:flex; align-items:center; gap:.45rem; font-size:.82rem; color:{P['faint']}; padding:.32rem .75rem .32rem .4rem;
             border-radius:999px; border:1px solid {P['border']}; background:{P['surface2']};}}
.journey .j b {{display:inline-flex; width:1.35rem; height:1.35rem; border-radius:50%; align-items:center; justify-content:center;
               font-size:.72rem; background:{P['raised']}; color:{P['muted']};}}
.journey .j.done {{color:{P['muted']};}} .journey .j.done b {{background:{P['accent2']}33; color:{P['accent']};}}
.journey .j.now {{color:{P['text']}; border-color:{P['accent']}88;}} .journey .j.now b {{background:{P['accent']}; color:{P['bg']};}}
.journey .arrow {{color:{P['faint']}; align-self:center; font-size:.8rem;}}
/* cards (st.container(key="card_...")) */
[class*="st-key-card"] {{background:{P['surface']}; border:1px solid {P['border']}; border-radius:14px; padding:1.15rem 1.3rem 1.2rem 1.3rem;}}
[class*="st-key-cardaccent"] {{border-color:{P['accent']}55; box-shadow:0 0 0 1px {P['accent']}14 inset;}}
.ch {{display:flex; align-items:center; gap:.6rem; margin-bottom:.15rem;}}
.ch .n {{display:inline-flex; width:1.6rem; height:1.6rem; border-radius:8px; align-items:center; justify-content:center;
        font-size:.8rem; font-weight:700; background:{P['accent']}1f; color:{P['accent']}; border:1px solid {P['accent']}44;}}
.ch .t {{font-size:1.08rem; font-weight:650; color:{P['text']};}}
.cs {{color:{P['muted']}; font-size:.9rem; margin:.1rem 0 .8rem 0; line-height:1.5;}}
.eyebrow {{font-size:.72rem; font-weight:650; letter-spacing:.08em; text-transform:uppercase; color:{P['faint']}; margin:.2rem 0 .45rem 0;}}
.note {{color:{P['muted']}; font-size:.84rem; line-height:1.5;}}
.faint {{color:{P['faint']}; font-size:.8rem;}}
/* badges */
.badge {{display:inline-flex; align-items:center; gap:.4rem; padding:.3rem .75rem; border-radius:999px; font-weight:600; font-size:.88rem;}}
.badge.ok {{background:{OK}1a; color:{OK}; border:1px solid {OK}55;}}
.badge.bad {{background:{BAD}1a; color:{BAD}; border:1px solid {BAD}55;}}
.badge.warn {{background:{WARN}1a; color:{WARN}; border:1px solid {WARN}55;}}
.src {{display:inline-block; font-size:.68rem; font-weight:600; padding:.08rem .45rem; border-radius:6px; margin-left:.35rem;
      vertical-align:1px; white-space:nowrap;}}
.src-stated {{background:{P['accent2']}26; color:{P['stated']};}} .src-inferred {{background:{WARN}22; color:{WARN};}}
.src-default {{background:{P['raised']}; color:{P['muted']};}} .src-edited {{background:{P['accent']}26; color:{P['accent']};}}
.src-none {{background:transparent; color:{P['faint']}; border:1px dashed {P['border2']};}}
/* key-value and lists */
.kv {{display:grid; grid-template-columns: minmax(110px, 40%) 1fr; row-gap:.42rem; column-gap:.8rem; font-size:.88rem;}}
.kv .k {{color:{P['muted']};}} .kv .v {{color:{P['text']}; word-break:break-word;}}
.plabel {{font-size:.86rem; color:{P['text']}; font-weight:550; line-height:1.3;}}
.pnote {{font-size:.75rem; color:{P['faint']}; line-height:1.35; margin-top:.1rem;}}
.unit-h {{font-size:.9rem; font-weight:650; color:{P['text']}; margin-bottom:.25rem;}}
/* prompt comparison */
.quote {{background:{P['surface2']}; border:1px solid {P['border']}; border-radius:10px; padding:.75rem .9rem; color:{P['muted']};
        font-size:.9rem; line-height:1.55; min-height:120px;}}
.diff {{background:{P['surface2']}; border:1px solid {P['border']}; border-radius:10px; padding:.75rem .9rem; font-size:.88rem;
       line-height:1.7; color:{P['muted']};}}
.diff ins {{text-decoration:none; background:{OK}22; color:{P['ins']}; border-radius:4px; padding:0 .15rem;}}
.diff del {{background:{BAD}1c; color:{P['del']}; border-radius:4px; padding:0 .15rem;}}
.attn {{border-left:3px solid {WARN}; background:{WARN}0f; border-radius:8px; padding:.55rem .8rem; margin:.4rem 0; font-size:.86rem;
       color:{P['text']};}}
.attn .alt {{color:{P['muted']}; font-size:.8rem; margin-top:.15rem;}}
.info {{border-left:3px solid {P['accent']}; background:{P['accent']}0f; border-radius:8px; padding:.55rem .8rem; margin:.4rem 0;
       font-size:.86rem; color:{P['text']};}}
.issue {{border-left:3px solid {BAD}; background:{BAD}10; border-radius:8px; padding:.55rem .85rem; margin:.4rem 0;}}
.issue .p {{font-weight:650; color:{BAD}; font-size:.82rem;}} .issue .m {{color:{P['text']}; font-size:.87rem;}}
/* progress */
.prog {{display:flex; flex-direction:column; gap:.15rem;}}
.ps {{display:flex; align-items:center; gap:.7rem; padding:.42rem .2rem; font-size:.92rem; color:{P['faint']};}}
.ps .ic {{width:1.45rem; height:1.45rem; border-radius:50%; display:inline-flex; align-items:center; justify-content:center;
         font-size:.75rem; font-weight:700; border:1px solid {P['border2']};}}
.ps.done {{color:{P['text']};}} .ps.done .ic {{background:{OK}22; color:{OK}; border-color:{OK}55;}}
.ps.active {{color:{P['text']};}} .ps.active .ic {{border-color:{P['accent']}; color:{P['accent']}; animation: pulse 1.2s ease-in-out infinite;}}
.ps.failed .ic {{background:{WARN}22; color:{WARN}; border-color:{WARN}66;}} .ps.failed {{color:{P['text']};}}
.ps.stopped .ic {{background:{BAD}22; color:{BAD}; border-color:{BAD}66;}}
.ps .d {{color:{P['faint']}; font-size:.8rem; margin-left:auto;}}
@keyframes pulse {{0%,100% {{box-shadow:0 0 0 0 {P['accent']}55;}} 50% {{box-shadow:0 0 0 5px {P['accent']}00;}}}}
/* result */
.status {{display:flex; align-items:center; gap:.8rem;}}
.status .big {{font-size:1.15rem; font-weight:650; color:{OK};}}
.status .ico {{width:2.3rem; height:2.3rem; border-radius:10px; display:inline-flex; align-items:center; justify-content:center;
             background:{OK}1f; color:{OK}; font-weight:800; border:1px solid {OK}55;}}
.meta {{display:grid; grid-template-columns:1fr 1fr; gap:.5rem .9rem; margin-top:.85rem; font-size:.84rem;}}
.meta .k {{color:{P['faint']}; font-size:.72rem; text-transform:uppercase; letter-spacing:.06em;}} .meta .v {{color:{P['text']};}}
.desc {{font-size:.95rem; line-height:1.6; color:{P['text']}; margin:.85rem .1rem .2rem .1rem;}}
.atable {{width:100%; border-collapse:collapse; font-size:.86rem; border:none !important;}}
.atable tr, .atable td {{border-left:none !important; border-right:none !important; border-top:none !important;}}
.atable td {{padding:.42rem .3rem; border-bottom:1px solid {P['border']}; vertical-align:top; color:{P['text']};}}
.atable td.k {{color:{P['muted']}; width:34%;}} .atable td.n {{color:{P['faint']}; font-size:.78rem;}}
.tierrow {{display:flex; align-items:center; gap:.65rem; padding:.48rem 0; border-bottom:1px solid {P['border']};}}
.tierrow:last-child {{border-bottom:none;}}
.tierrow .ic {{width:1.5rem; height:1.5rem; border-radius:50%; display:inline-flex; align-items:center; justify-content:center;
              font-size:.75rem; font-weight:800; flex-shrink:0;}}
.tierrow .ic.ok {{background:{OK}22; color:{OK};}} .tierrow .ic.bad {{background:{BAD}22; color:{BAD};}}
.tierrow .ic.warn {{background:{WARN}22; color:{WARN};}} .tierrow .ic.na {{background:{P['raised']}; color:{P['faint']};}}
.tierrow .t {{font-size:.9rem; color:{P['text']}; font-weight:550;}} .tierrow .s {{font-size:.76rem; color:{P['faint']};}}
.tierrow .c {{margin-left:auto; font-size:.78rem; color:{P['muted']}; white-space:nowrap;}}
.vs {{display:grid; grid-template-columns:1fr 1fr; gap:.8rem; margin-bottom:.8rem;}}
.vs .card {{border-radius:12px; padding:.9rem 1rem; border:1px solid {P['border']}; background:{P['surface2']};}}
.vs .card .h {{font-size:.72rem; letter-spacing:.07em; text-transform:uppercase; color:{P['faint']};}}
.vs .card .big {{font-size:1.3rem; font-weight:700; margin:.2rem 0;}} .vs .card .sub {{color:{P['muted']}; font-size:.86rem;}}
/* stats */
.stats {{display:grid; grid-template-columns:repeat(4, 1fr); gap:.7rem;}}
.stat {{background:{P['surface2']}; border:1px solid {P['border']}; border-radius:12px; padding:.75rem .9rem;}}
.stat .v {{font-size:1.25rem; font-weight:650; color:{P['text']};}} .stat .l {{font-size:.78rem; color:{P['muted']}; margin-top:.15rem; line-height:1.4;}}
.strip {{display:flex; flex-wrap:wrap; gap:1.4rem; font-size:.82rem; color:{P['faint']}; padding:.9rem 0 0 0; border-top:1px solid {P['border']}; margin-top:2rem;}}
.strip b {{color:{P['muted']}; font-weight:600;}}
.recent {{display:flex; align-items:center; gap:.6rem; font-size:.86rem; color:{P['text']};}}
.recent .when {{color:{P['faint']}; font-size:.78rem; white-space:nowrap;}}
.steps4 {{display:grid; grid-template-columns:repeat(4, 1fr); gap:.7rem;}}
.steps4 div {{background:{P['surface2']}; border:1px solid {P['border']}; border-radius:12px; padding:.8rem .9rem; font-size:.85rem; color:{P['muted']}; line-height:1.5;}}
.steps4 b {{display:block; color:{P['text']}; margin-bottom:.2rem;}}
/* widgets */
div.stButton > button, div.stDownloadButton > button {{border-radius:10px; font-weight:550; transition: all .12s ease;}}
div.stButton > button:hover, div.stDownloadButton > button:hover {{transform: translateY(-1px);}}
.stTextArea textarea {{font-size:.95rem; line-height:1.55; background:{P['surface2']}; border-radius:10px;}}
[data-testid="stExpander"] details {{border-color:{P['border']}; border-radius:12px; background:{P['surface']};}}
[data-testid="stExpander"] summary p {{font-size:.9rem; font-weight:550;}}
/* navigation */
.st-key-brand button {{padding:.2rem .4rem .2rem 46px !important; min-height:40px; border:none !important; box-shadow:none !important;}}
.st-key-brand button p {{font-size:1.32rem !important; font-weight:700 !important; color:{P['text']} !important; letter-spacing:-.02em;}}
.st-key-brand button:hover {{transform:none !important;}} .st-key-brand button:hover p {{color:{P['accent']} !important;}}
/* page headers (Build, Validate, About) */
.phead {{margin:.4rem 0 1.1rem 0;}}
.phead .h {{font-size:clamp(1.9rem, 3.2vw, 2.6rem); font-weight:700; letter-spacing:-.03em; margin:.25rem 0 .5rem 0; color:{P['text']}; line-height:1.1;}}
.phead .h span {{color:{P['accent']};}}
.phead p {{color:{P['muted']}; font-size:1rem; line-height:1.6; max-width:880px; margin:0;}}
.sec-eyebrow {{font-size:.78rem; font-weight:650; letter-spacing:.16em; text-transform:uppercase; color:{P['accent']};}}
/* landing: hero */
.st-key-hero {{position:relative; padding:3.2rem 0 0 0; min-height:calc(100vh - 120px);}}
.st-key-hero .glow {{position:absolute; border-radius:50%; filter:blur(70px); pointer-events:none; z-index:0;}}
.st-key-hero .g1 {{width:520px; height:420px; left:-140px; top:-60px; background:{P['accent2']}26;}}
.st-key-hero .g2 {{width:420px; height:360px; left:28%; top:52%; background:{P['accent']}14;}}
.h-eyebrow {{display:inline-flex; align-items:center; gap:.55rem; font-size:.95rem; font-weight:650; letter-spacing:.2em;
            text-transform:uppercase; color:{P['accent']};}}
.h-eyebrow .dot {{width:.55rem; height:.55rem; border-radius:50%; background:{P['accent']}; box-shadow:0 0 14px {P['accent']};}}
.h-title {{font-size:clamp(2.4rem, 4.3vw, 3.9rem); font-weight:700; line-height:1.03; letter-spacing:-.045em; margin:1rem 0 1.4rem 0;}}
.h-title span {{display:block; color:{P['text']};}}
.h-title span.grad {{background:linear-gradient(92deg, {P['grad1']} 0%, {P['accent']} 45%, {P['grad2']} 100%); -webkit-background-clip:text;
                    background-clip:text; color:transparent;}}
.h-sub {{font-size:1.14rem; line-height:1.7; color:{P['muted']}; max-width:34rem; margin:0;}}
.st-key-herovis iframe {{-webkit-mask-image:radial-gradient(closest-side, #000 72%, transparent 100%);
                        mask-image:radial-gradient(closest-side, #000 72%, transparent 100%);}}
.caption {{text-align:center; color:{P['faint']}; font-size:.78rem; margin-top:.2rem; line-height:1.4;}}
.scroll-cue {{text-align:center; margin:2.2rem 0 1rem 0; color:{P['faint']}; font-size:.72rem; letter-spacing:.18em; text-transform:uppercase;}}
.scroll-cue .m {{width:22px; height:36px; border:2px solid {P['border2']}; border-radius:12px; margin:.7rem auto 0; position:relative;}}
.scroll-cue .m::after {{content:""; position:absolute; left:50%; top:7px; width:4px; height:8px; margin-left:-2px; border-radius:2px;
                       background:{P['accent']}; animation:wheel 1.9s ease-in-out infinite;}}
/* landing: sections */
.st-key-intro {{padding:7rem 0 2rem 0;}}
.st-key-introvis, .st-key-herovis, [class*="st-key-excard_"],
:is(.st-key-introvis, .st-key-herovis, [class*="st-key-excard_"]) [data-testid="stElementContainer"],
:is(.st-key-introvis, [class*="st-key-excard_"]) [data-testid="stElementContainer"]:has(img) div {{width:100% !important;}}
.st-key-introvis img {{-webkit-mask-image:radial-gradient(closest-side, #000 62%, transparent 100%);
                      mask-image:radial-gradient(closest-side, #000 62%, transparent 100%);}}
.sec {{padding:7rem 0 2.2rem 0;}}
.sec-title {{font-size:clamp(2rem, 3.6vw, 3.1rem); font-weight:700; line-height:1.08; letter-spacing:-.035em; color:{P['text']};
            margin:.7rem 0 1.1rem 0; max-width:40rem;}}
.sec-text {{font-size:1.1rem; line-height:1.75; color:{P['muted']}; max-width:36rem;}}
.chips2 {{display:flex; flex-wrap:wrap; gap:.5rem; margin-top:1.4rem;}}
.chips2 span {{font-size:.82rem; color:{P['text']}; padding:.38rem .8rem; border-radius:999px; border:1px solid {P['border2']};
              background:{P['surface2']};}}
.flow {{position:relative; display:grid; grid-template-columns:repeat(4, 1fr); gap:1.1rem;}}
.flow::before {{content:""; position:absolute; left:12.5%; right:12.5%; top:2.05rem; height:1px;
               background:linear-gradient(90deg, transparent, {P['accent']}88, {P['accent2']}88, transparent);}}
.fstep {{position:relative; text-align:center; padding:0 .4rem;}}
.fstep .fi {{width:4.1rem; height:4.1rem; margin:0 auto; border-radius:50%; display:flex; align-items:center; justify-content:center;
            background:{P['surface']}; border:1px solid {P['border2']}; color:{P['accent']}; box-shadow:0 0 0 6px {P['bg']};}}
.fstep .fi svg {{width:1.7rem; height:1.7rem;}}
.fstep .fn {{margin-top:1rem; font-size:.75rem; color:{P['faint']}; font-weight:600; letter-spacing:.1em;}}
.fstep .ft {{font-size:1.02rem; font-weight:700; letter-spacing:.14em; color:{P['text']}; margin:.25rem 0 .5rem 0;}}
.fstep .fd {{font-size:.9rem; line-height:1.6; color:{P['muted']}; max-width:17rem; margin:0 auto;}}
/* landing: Build / Validate cards (identical structure, sizes and hover) */
[class*="st-key-landcard_"] {{background:linear-gradient(180deg, {P['surface']} 0%, {P['surface2']} 100%); border:1px solid {P['border']};
                              border-radius:26px; padding:1.4rem 1.6rem 1.7rem 1.6rem; gap:.4rem;
                              transition:transform .35s cubic-bezier(.2,.7,.2,1), border-color .35s, box-shadow .35s;}}
[class*="st-key-landcard_"]:hover {{transform:translateY(-6px); border-color:{P['accent']}66; box-shadow:0 34px 70px -34px {P['accent']}66;}}
[class*="st-key-landcard_"] iframe {{border-radius:18px;}}
.lc-title {{font-size:2.3rem; font-weight:700; letter-spacing:-.035em; color:{P['text']}; margin-top:.5rem; line-height:1.1;}}
.lc-sub {{font-size:1.12rem; color:{P['text']}; margin:.35rem 0 .5rem 0; font-weight:550;}}
.lc-desc {{font-size:.98rem; line-height:1.65; color:{P['muted']}; min-height:4.95em; margin-bottom:.6rem;}}
[class*="st-key-landcard_"] button {{min-height:48px; border-radius:12px;}} [class*="st-key-landcard_"] button p {{font-size:1rem; font-weight:600;}}
.st-key-learncta {{margin-top:1.4rem; background:{P['surface2']}; border:1px solid {P['border']}; border-radius:18px; padding:1.1rem 1.6rem;}}
.pgrid {{display:grid; grid-template-columns:repeat(3, 1fr); gap:1.1rem; margin-top:.4rem;}}
.pcard {{background:{P['surface']}; border:1px solid {P['border']}; border-radius:16px; padding:1.3rem 1.4rem; display:flex;
        flex-direction:column; transition:border-color .25s, transform .25s;}}
.pcard:hover {{border-color:{P['accent']}66; transform:translateY(-3px);}}
.pcard .av {{width:3.2rem; height:3.2rem; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700;
            font-size:1.05rem; color:{P['bg']}; background:linear-gradient(135deg, {P['accent']}, {P['accent2']}); margin-bottom:.8rem;}}
.pcard .pn {{font-size:1.1rem; font-weight:650; color:{P['text']};}}
.pcard .pr {{font-size:.8rem; color:{P['accent']}; margin:.2rem 0 .6rem 0; line-height:1.45;}}
.pcard p {{color:{P['muted']}; font-size:.88rem; line-height:1.6; margin:0 0 .7rem 0; flex:1;}}
.pcard a, ol.refs a {{color:{P['accent']}; text-decoration:none; font-size:.84rem; word-break:break-all;}}
.pcard a:hover, ol.refs a:hover {{text-decoration:underline;}}
.rgroup {{font-size:.74rem; font-weight:650; letter-spacing:.1em; text-transform:uppercase; color:{P['faint']}; margin:.9rem 0 .3rem 0;}}
.rgroup:first-child {{margin-top:0;}}
ol.refs {{margin:0 0 .3rem 1.1rem; padding:0; color:{P['muted']}; font-size:.87rem; line-height:1.6;}}
ol.refs li {{margin:.25rem 0;}}
.foot {{display:flex; justify-content:center; gap:1.6rem; flex-wrap:wrap; margin:5rem 0 1rem 0; padding-top:1.4rem;
       border-top:1px solid {P['border']}; color:{P['faint']}; font-size:.8rem;}}
.foot span:first-child {{color:{P['muted']}; font-weight:650;}}
/* example cards (Build) */
[class*="st-key-excard_"] {{background:{P['surface2']}; border:1px solid {P['border']}; border-radius:14px; padding:.6rem .6rem .75rem .6rem;
                            gap:.35rem; transition:border-color .25s, transform .25s;}}
[class*="st-key-excard_"]:hover {{border-color:{P['accent']}66; transform:translateY(-2px);}}
[class*="st-key-excard_"] img {{aspect-ratio:16 / 10; object-fit:cover; border-radius:10px; width:100%;}}
.ex-t {{font-size:.92rem; font-weight:650; color:{P['text']}; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; margin-top:.2rem;}}
.ex-d {{font-size:.78rem; line-height:1.45; color:{P['muted']}; height:4.35em; margin-bottom:.35rem; display:-webkit-box; -webkit-line-clamp:3;
       -webkit-box-orient:vertical; overflow:hidden;}}
/* information cards (About): equal heights through the grid */
.grid2 {{display:grid; grid-template-columns:1fr 1fr; gap:1.1rem;}}
.icard {{background:{P['surface']}; border:1px solid {P['border']}; border-radius:16px; padding:1.25rem 1.4rem;}}
.icard .ih {{font-size:1.08rem; font-weight:650; color:{P['text']}; margin-bottom:.6rem;}}
.icard p {{color:{P['muted']}; font-size:.92rem; line-height:1.65; margin:.2rem 0 .6rem 0;}}
/* motion: entrance on load, reveal on scroll (scroll-driven CSS, no script); none for reduced motion */
@keyframes fadeUp {{from {{opacity:0; transform:translateY(22px);}} to {{opacity:1; transform:none;}}}}
@keyframes wheel {{0% {{opacity:0; transform:translateY(0);}} 30% {{opacity:1;}} 80% {{opacity:0; transform:translateY(12px);}} 100% {{opacity:0;}}}}
@keyframes reveal {{from {{opacity:0; transform:translateY(46px) scale(.985);}} to {{opacity:1; transform:none;}}}}
@keyframes drift {{from {{transform:translateY(34px);}} to {{transform:translateY(-34px);}}}}
@keyframes floaty {{0%, 100% {{transform:translateY(0);}} 50% {{transform:translateY(-10px);}}}}
@media (prefers-reduced-motion: no-preference) {{
  .fade-up {{animation:fadeUp .9s cubic-bezier(.2,.7,.2,1) both;}} .d1 {{animation-delay:.12s;}} .d2 {{animation-delay:.26s;}} .d3 {{animation-delay:.42s;}}
  .st-key-introvis {{animation:floaty 7s ease-in-out infinite;}}
  @supports (animation-timeline: view()) {{
    .reveal, [class*="st-key-landcard_"] {{animation:reveal linear both; animation-timeline:view(); animation-range:entry 5% cover 28%;}}
    .fstep.reveal {{animation-range:entry calc(5% + var(--i) * 6%) cover calc(26% + var(--i) * 4%);}}
    .st-key-intro [data-testid="stColumn"]:first-child {{animation:drift linear both; animation-timeline:view(); animation-range:cover;}}
  }}
}}
@media (prefers-reduced-motion: reduce) {{ .scroll-cue .m::after {{animation:none; opacity:1;}} }}
{"" if MODE == "Dark" else ".st-key-herovis iframe, .st-key-introvis img {-webkit-mask-image:none !important; mask-image:none !important; border-radius:22px;}"}
@media (max-width: 900px) {{
  .pgrid {{grid-template-columns:1fr;}}
  .stats, .steps4, .flow {{grid-template-columns: 1fr 1fr;}} .vs, .grid2 {{grid-template-columns:1fr;}} .hero h1 {{font-size:1.6rem;}}
  .flow {{row-gap:2.2rem;}} .flow::before {{display:none;}} .st-key-hero {{min-height:auto; padding-top:1.4rem;}}
  .sec, .st-key-intro {{padding-top:4rem;}}
  .journey .arrow {{display:none;}}
}}
@media (max-width: 520px) {{ .flow {{grid-template-columns:1fr;}} .lc-title {{font-size:1.9rem;}} }}
</style>""", unsafe_allow_html=True)

HERE = os.path.dirname(os.path.abspath(__file__))
LOGO = f"""<svg width="34" height="34" viewBox="0 0 34 34" fill="none" xmlns="http://www.w3.org/2000/svg">
<rect x="0.5" y="0.5" width="33" height="33" rx="9" fill="{P['surface']}" stroke="{P['border2']}"/>
<ellipse cx="17" cy="17" rx="11" ry="4.3" stroke="{P['accent']}" stroke-width="1.4"/>
<ellipse cx="17" cy="17" rx="11" ry="4.3" stroke="{P['accent']}" stroke-width="1.4" transform="rotate(60 17 17)"/>
<ellipse cx="17" cy="17" rx="11" ry="4.3" stroke="{P['accent2']}" stroke-width="1.4" transform="rotate(-60 17 17)"/>
<circle cx="17" cy="17" r="2.6" fill="{P['accent']}"/></svg>"""


# --------------------------------------------------------------------------------------------- helpers
def esc(x) -> str:
    return _html.escape(str(x))


def md(html: str):
    st.markdown(html, unsafe_allow_html=True)


def card_head(n, title: str, sub: str = ""):
    md(f"<div class='ch'>{f'<span class=n>{n}</span>' if n else ''}<span class='t'>{esc(title)}</span></div>"
       + (f"<div class='cs'>{sub}</div>" if sub else ""))


def src_badge(source) -> str:
    label, cls = SOURCES.get(source, SOURCES[None])
    return f"<span class='src {cls}'>{label}</span>"


def events(run_dir: str) -> list:
    path = os.path.join(run_dir, "trace.jsonl")
    out = []
    if os.path.exists(path):
        for line in open(path):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass                              # the last line may still be being written
    return out


def recorded() -> dict:
    out = {}
    for d in sorted(glob.glob(os.path.join(ROOT, "runs", "requests", "*")), key=os.path.getmtime, reverse=True):
        ev = events(d)
        if ev and ev[0]["event"] == "start" and any(e["event"] == "stop" for e in ev):
            out.setdefault(ev[0]["input"].strip(), d)
    return out


def recent_runs(n: int = 8) -> list:
    out = []
    for d in sorted(glob.glob(os.path.join(ROOT, "runs", "requests", "web_*")), key=os.path.getmtime, reverse=True):
        ev = events(d)
        stop = next((e for e in ev if e["event"] == "stop"), None)
        if ev and ev[0]["event"] == "start" and stop:
            out.append((d, ev[0]["input"].strip(), str(stop.get("stop", "")), os.path.getmtime(d)))
        if len(out) >= n:
            break
    return out


def ago(ts: float) -> str:
    s = time.time() - ts
    if s < 3600:
        return f"{max(1, int(s // 60))} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    return _dt.datetime.fromtimestamp(ts).strftime("%d %b")


@st.cache_data(show_spinner=False)
def perf_stats() -> dict:
    """Platform figures read from the project's own result files (not typed in by hand)."""
    out = {}
    try:
        rows = list(csv.DictReader(open(os.path.join(ROOT, "docs", "validator_matrix.csv"))))
        bad = [r for r in rows if r["kind"] == "corrupted"]
        out["caught"] = (sum(r["status"].startswith("CAUGHT") for r in bad), len(bad))
    except (OSError, KeyError):
        pass
    try:
        txt = open(os.path.join(ROOT, "docs", "PROPERTIES.md")).read()
        out["properties"] = int(re.search(r"Totals:\*\*\s*(\d+) properties", txt).group(1))
    except (OSError, AttributeError):
        pass
    tests = sorted(glob.glob(os.path.join(ROOT, "runs", "exp", "test_*", "agent", "results.json")))
    if tests:
        runs = json.load(open(tests[-1]))["runs"]
        out["test"] = (sum(bool(r.get("success")) for r in runs), len(runs))
        lat = [r["latency_s"] for r in runs if r.get("latency_s")]
        if lat:
            out["latency"] = statistics.mean(lat)            # the figure the report quotes (docs/RESULTS_TEST.md)
    return out


@st.cache_data(show_spinner=False)
def tier_checks(path: str, spec_json: str) -> list:
    """Tier 0-2 checks of the accepted file for the result panel (Tier 3 ran inside the agent's loop)."""
    res = validate(path, declared_config_for(json.loads(spec_json)), run_tier3=False)
    return [{"tier": c.tier, "property": c.property, "name": c.name.replace("_", " "), "verdict": c.verdict,
             "message": c.message} for c in res.checks]


@st.cache_data(show_spinner=False)
def catalogue() -> tuple:
    return A.mineral_catalogue(), A.usable_surfaces()


def viewer_html(path: str, height: int) -> str:
    return viewer.html(path, height=height, bg=P["viewer"], box=P["accent"], border=P["border"], panel=P["surface"],
                       text=P["text"], muted=P["muted"], accent=P["accent"])


def diff_html(a: str, b: str) -> str:
    """Word-level difference between the original and the suggested request."""
    wa, wb = a.split(), b.split()
    out = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(a=wa, b=wb, autojunk=False).get_opcodes():
        if op == "equal":
            out.append(esc(" ".join(wa[i1:i2])))
        if op in ("delete", "replace"):
            out.append(f"<del>{esc(' '.join(wa[i1:i2]))}</del>")
        if op in ("insert", "replace"):
            out.append(f"<ins>{esc(' '.join(wb[j1:j2]))}</ins>")
    return " ".join(out)


# --------------------------------------------------------------------------------------------- progress
STEPS = ["Understanding the molecular request", "Selecting the molecular builder", "Generating the molecular structure",
         "Structural validation (Tiers 0–1)", "Physical plausibility checks (Tier 2)",
         "LAMMPS compatibility test (Tier 3)", "Preparing the final data file"]


def step_states(evs: list) -> list:
    """[(name, state, detail)] from the agent's trace; a stage is done only when its event is in the trace."""
    responded = any(e["event"] == "response" for e in evs)
    tools = [e for e in evs if e["event"] == "tool" and e["name"] == "build_data_file"]
    oks = [i for i, e in enumerate(evs) if e["event"] == "tool" and e["name"] == "build_data_file" and (e.get("result") or {}).get("ok")]
    vals = [i for i, e in enumerate(evs) if e["event"] == "validation" and e.get("verdict") != "NO_BUILD"]
    stop = next((e for e in evs if e["event"] == "stop"), None)
    accepted = bool(stop) and str(stop.get("stop", "")).startswith("accepted")
    refused = sum(1 for e in tools if not (e.get("result") or {}).get("ok"))
    builder = (tools[-1].get("input") or {}).get("builder") if tools else None
    s = ["pending"] * 7
    d = [""] * 7
    s[0] = "done" if responded else "active"
    if tools:
        s[1], d[1] = "done", f"{builder} builder" if builder else ""
    elif responded:
        s[1] = "active"
    if oks:
        s[2] = "done"
        f = (evs[oks[-1]].get("result") or {}).get("facts") or {}
        d[2] = f"{f.get('atoms', 0):,} atoms" if f else ""
    elif tools:
        s[2] = "active"
    if refused and not oks:
        d[2] = f"builder asked for a revision ({refused}×)"
    if oks:
        last_val = evs[vals[-1]] if vals and vals[-1] > oks[-1] else None
        if last_val is None:
            s[3] = "active"
        elif last_val.get("passed"):
            s[3] = s[4] = s[5] = "done"
            d[5] = "passed"
        else:
            tiers = [int(c["property"][1]) for c in last_val.get("checks", []) if re.match(r"P\d", str(c.get("property", "")))]
            failed_stage = {0: 3, 1: 3, 2: 4, 3: 5}[min(tiers) if tiers else 3]
            for k in (3, 4, 5):
                s[k] = "done" if k < failed_stage else "failed" if k == failed_stage else "pending"
            d[failed_stage] = "issue found — the agent revises"
    if accepted:
        s[6] = "done"
    elif stop:
        s[6] = "stopped"
    elif s[5] == "done":
        s[6] = "active"
    names = list(STEPS)
    if stop and not accepted:
        names[6] = "Declined — no file written" if "declined" in str(stop.get("stop")) else "Stopped — no file written"
    return list(zip(names, s, d))


def progress_html(evs: list, elapsed: float = None) -> str:
    icons = {"done": "✓", "active": "•", "pending": "", "failed": "!", "stopped": "✕"}
    rows = "".join(f"<div class='ps {s}'><span class='ic'>{icons[s]}</span><span>{esc(n)}</span>"
                   f"<span class='d'>{esc(d)}</span></div>" for n, s, d in step_states(evs))
    att = max([int(e.get("attempt") or 1) for e in evs if e.get("attempt")] or [1])
    foot = f"<div class='faint' style='margin-top:.5rem'>Attempt {att}" + (f" · {elapsed:.0f} s" if elapsed is not None else "") + "</div>"
    return f"<div class='prog'>{rows}</div>{foot}"


def log_lines(evs: list) -> list:
    L = []
    for e in evs:
        if e["event"] == "tool":
            r = e.get("result") or {}
            if e["name"] == "build_data_file":
                L.append(f"Builder wrote {r.get('build')}: {r.get('facts', {}).get('atoms', '?')} atoms" if r.get("ok")
                         else f"Builder refused: {str(r.get('error', ''))[:160]} — the agent revises the specification")
            elif e["name"] == "get_model_info":
                L.append(f"Looked up mineral model {(e.get('input') or {}).get('model')}")
            else:
                L.append("Consulted a worked example")
        elif e["event"] == "validation" and e.get("verdict") != "NO_BUILD":
            L.append("Validator: every Tier 0–3 check passed" if e.get("passed") else
                     "Validator: " + (", ".join(c["property"] for c in e.get("checks", [])) or e.get("verdict")))
        elif e["event"] == "feedback":
            L.append("Feedback to the agent: " + e["text"][:160])
    return L


# --------------------------------------------------------------------------------------------- configuration state
def set_request(text: str):
    """Callback: replace the request text (callbacks run before the widgets are drawn)."""
    reset_analysis()
    st.session_state["request"] = text


def use_suggestion():
    S = st.session_state
    S["request"] = S["sugg_text"]
    S["analysis"]["original"] = S["sugg_text"]


def reanalyse_suggestion():
    S = st.session_state
    S["request"] = S["sugg_text"]
    S["refine_now"] = True


def reset_analysis():
    for k in [k for k in st.session_state if k.startswith("c_")]:
        del st.session_state[k]
    for k in ("analysis", "sugg_custom", "sugg_text"):
        st.session_state.pop(k, None)


def widget_values(a: dict) -> dict:
    """Session-state widget values for an assistant spec (keys c_*)."""
    w = {"c_ff": a["force_field"]}
    if a["builder"] == "minerals":
        m = a["mineral"]
        w.update(c_model=m["model"], c_sc0=m["supercell"][0], c_sc1=m["supercell"][1], c_sc2=m["supercell"][2])
        return w
    p = a["pce"]
    ion = p.get("counterion")
    w.update(c_nch=int(p["n_chains"]), c_seq=p["sequence"]["mode"], c_head=p["end_groups"][0], c_tail=p["end_groups"][1],
             c_ion=ion if ion else "none", c_pad=float(p.get("box_padding") if p.get("box_padding") is not None else 2.0))
    counts = {c["label"]: int(c["count"]) for c in p["composition"]}
    for m in p["monomers"]:
        L, k = m["label"], m["kind"]
        w[f"c_u_{L}_count"] = counts.get(L, 0)
        if k == "acid":
            w[f"c_u_{L}_type"] = "meth" if m.get("alpha_methyl") else "acr"
            w[f"c_u_{L}_dep"] = 1 if m.get("deprotonated") else 0
        elif k == "diacid":
            w[f"c_u_{L}_type"] = "maleic"
            w[f"c_u_{L}_dep"] = int(m.get("deprotonated") or 0)
        else:
            w[f"c_u_{L}_type"] = ("meth" if m.get("alpha_methyl") else "acr") if k == "ester_peg" else \
                A.ETHER.get((bool(m.get("alpha_methyl")), int(m.get("spacer") or 1)), "APEG")
            w[f"c_u_{L}_eo"] = int(m.get("eo_units") or 1)
            w[f"c_u_{L}_end"] = m.get("end") or ("OCH3" if k == "ester_peg" else "OH")
    if a["builder"] == "composite":
        s = a["surface"]
        auto = s["supercell"] == "auto"
        sc = [1, 1, 1] if auto else list(s["supercell"])
        w.update(c_surf=s["model"], c_sauto=auto, c_ss0=sc[0], c_ss1=sc[1], c_ss2=sc[2],
                 c_h=float(a.get("height") if a.get("height") is not None else 3.0), c_orient=a.get("orientation") or "flat")
    return w


def spec_from_widgets(a0: dict) -> dict:
    """The assistant spec with the user's edits applied (inverse of widget_values)."""
    S = st.session_state
    a = copy.deepcopy(a0)
    a["force_field"] = S["c_ff"]
    if a["builder"] == "minerals":
        a["mineral"] = {"model": S["c_model"], "supercell": [int(S["c_sc0"]), int(S["c_sc1"]), int(S["c_sc2"])]}
        return a
    p = a["pce"]
    for m in p["monomers"]:
        L, k = m["label"], m["kind"]
        t = S.get(f"c_u_{L}_type")
        if k == "acid":
            m["alpha_methyl"], m["deprotonated"] = t == "meth", int(S[f"c_u_{L}_dep"])
        elif k == "diacid":
            m["deprotonated"] = int(S[f"c_u_{L}_dep"])
        else:
            if k == "ester_peg":
                m["alpha_methyl"] = t == "meth"
            else:
                m["alpha_methyl"], m["spacer"] = {v: k2 for k2, v in A.ETHER.items()}[t]
            m["eo_units"], m["end"] = int(S[f"c_u_{L}_eo"]), S[f"c_u_{L}_end"]
    counts = {m["label"]: int(S[f"c_u_{m['label']}_count"]) for m in p["monomers"]}
    p["composition"] = [{"label": L, "count": counts[L]} for L in [c["label"] for c in p["composition"]] if counts.get(L, 0) > 0]
    used = {c["label"] for c in p["composition"]}
    p["monomers"] = [m for m in p["monomers"] if m["label"] in used]
    p["n_chains"] = int(S["c_nch"])
    if S["c_seq"] != "explicit":
        p["sequence"] = {"mode": S["c_seq"], "explicit": None}
    p["end_groups"] = [S["c_head"], S["c_tail"]]
    p["counterion"] = None if S["c_ion"] == "none" else S["c_ion"]
    if a["builder"] == "pce":
        p["box_padding"] = float(S["c_pad"])
    else:
        p["box_padding"] = None
        a["surface"] = {"model": S["c_surf"],
                        "supercell": "auto" if S["c_sauto"] else [int(S["c_ss0"]), int(S["c_ss1"]), int(S["c_ss2"])]}
        a["height"], a["orientation"] = float(S["c_h"]), S["c_orient"]
    return a


def edited_keys(init: dict) -> set:
    return {k for k, v in init.items() if st.session_state.get(k) != v}


PARAM_OF = {"c_ff": "force_field", "c_model": "mineral.model", "c_sc0": "mineral.supercell", "c_sc1": "mineral.supercell",
            "c_sc2": "mineral.supercell", "c_nch": "n_chains", "c_seq": "sequence", "c_head": "end_groups",
            "c_tail": "end_groups", "c_ion": "counterion", "c_pad": "box_padding", "c_surf": "surface.model",
            "c_sauto": "surface.supercell", "c_ss0": "surface.supercell", "c_ss1": "surface.supercell",
            "c_ss2": "surface.supercell", "c_h": "height", "c_orient": "orientation"}


def param_key(widget_key: str) -> str:
    m = re.match(r"c_u_(.+)_(count|type|eo|end|dep)$", widget_key)
    if m:
        return f"unit.{m.group(1)}." + {"count": "count", "type": "type", "eo": "eo_units", "end": "end",
                                        "dep": "deprotonated"}[m.group(2)]
    return PARAM_OF.get(widget_key, widget_key)


def source_of(param: str, prov: dict, edited_params: set):
    if param in edited_params:
        return "edited"
    return (prov.get(param) or (None, ""))[0]


# --------------------------------------------------------------------------------------------- configuration panel
def prow(label: str, param: str, prov: dict, edited: set):
    """Left: label + where the value came from; right: the widget column."""
    left, right = st.columns([1, 1.25], vertical_alignment="center")
    note = (prov.get(param) or (None, ""))[1]
    left.markdown(f"<div class='plabel'>{esc(label)}{src_badge(source_of(param, prov, edited))}</div>"
                  + (f"<div class='pnote'>{esc(note)}</div>" if note and param not in edited else ""), unsafe_allow_html=True)
    return right


def config_panel(a0: dict, prov: dict) -> tuple:
    """Controls for the parameters this system uses. Returns (spec with edits, edited parameter keys)."""
    init = st.session_state["analysis"]["init"]
    edited = {param_key(k) for k in edited_keys(init)}
    minerals, surfaces = catalogue()
    names = {m["name"]: m for m in minerals}
    b = a0["builder"]
    md("<div class='eyebrow'>System</div>")
    c = st.columns(2, gap="large")
    with c[0]:
        prow("System type", "system", prov, edited).markdown(
            f"<div class='plabel' style='font-weight:500'>{ {'pce': 'PCE superplasticiser', 'minerals': 'Cement mineral', 'composite': 'PCE on a mineral surface'}[b]}</div>",
            unsafe_allow_html=True)
    with c[1]:
        prow("Force field", "force_field", prov, edited).selectbox(
            "Force field", ["pcff", "cvff"], key="c_ff", format_func=lambda x: {"pcff": "PCFF-INTERFACE (class II)", "cvff": "CVFF-INTERFACE (class I)"}[x],
            label_visibility="collapsed", help="INTERFACE FF 1.5. CVFF-INTERFACE covers PCE chemistry and, among minerals, only C3S and C3A.")
    if b == "minerals":
        md("<div class='eyebrow' style='margin-top:.9rem'>Mineral model</div>")
        c = st.columns(2, gap="large")
        with c[0]:
            opts = [m["name"] for m in minerals]
            if st.session_state["c_model"] not in opts:
                opts.insert(0, st.session_state["c_model"])
            prow("Model", "mineral.model", prov, edited).selectbox(
                "Model", opts, key="c_model", label_visibility="collapsed",
                format_func=lambda x: f"{x}" + (f"  ·  {', '.join(f.upper() for f in names[x]['ffs'])}" if x in names else ""))
        with c[1]:
            r = prow("Supercell (a × b × c)", "mineral.supercell", prov, edited)
            s = r.columns(3)
            for i in range(3):
                s[i].number_input(f"n{'abc'[i]}", 1, 20, key=f"c_sc{i}", label_visibility="collapsed")
        return spec_from_widgets(a0), edited
    p = a0["pce"]
    md("<div class='eyebrow' style='margin-top:1rem'>Molecular composition — per chain</div>")
    explicit = p["sequence"]["mode"] == "explicit"
    ucols = st.columns(2, gap="medium")
    for i, m in enumerate(p["monomers"]):
        Lb, k = m["label"], m["kind"]
        with ucols[i % 2]:
            with st.container(key=f"cardunit_{Lb}"):
                badges = " ".join(f"<span class='faint'>{n}</span>{src_badge(source_of(f'unit.{Lb}.{f}', prov, edited))}"
                                  for n, f in (("count", "count"), ("type", "type"), ("EO", "eo_units"), ("end", "end"),
                                               ("charge", "deprotonated"))
                                  if f in ("count", "type") or (f in ("eo_units", "end") and k in ("ester_peg", "ether_peg"))
                                  or (f == "deprotonated" and k in ("acid", "diacid")))
                md(f"<div class='unit-h'>Unit {esc(Lb)} · {esc(A.unit_name(m, short=True))}</div><div style='margin-bottom:.5rem'>{badges}</div>")
                w = st.columns(2)
                if k == "acid":
                    w[0].selectbox("Monomer", ["acr", "meth"], key=f"c_u_{Lb}_type",
                                   format_func=lambda x: {"acr": "Acrylic acid", "meth": "Methacrylic acid"}[x])
                    w[1].selectbox("Protonation", [1, 0], key=f"c_u_{Lb}_dep",
                                   format_func=lambda x: "Deprotonated (COO⁻)" if x else "Protonated (COOH)",
                                   help="Carboxylates (COO⁻) carry −1 e; the counter-ions neutralise them.")
                elif k == "diacid":
                    w[0].selectbox("Monomer", ["maleic"], key=f"c_u_{Lb}_type", format_func=lambda x: "Maleic acid")
                    w[1].selectbox("Carboxylates per unit", [2, 1, 0], key=f"c_u_{Lb}_dep",
                                   format_func=lambda x: {2: "2 COO⁻ (fully deprotonated)", 1: "1 COO⁻ (half)", 0: "0 (COOH, neutral)"}[x])
                else:
                    if k == "ester_peg":
                        w[0].selectbox("Side-chain type", ["meth", "acr"], key=f"c_u_{Lb}_type",
                                       format_func=lambda x: {"meth": "MPEG methacrylate ester", "acr": "PEG acrylate ester"}[x])
                    else:
                        w[0].selectbox("Side-chain type", ["APEG", "HPEG", "TPEG", "VPEG"], key=f"c_u_{Lb}_type",
                                       format_func=lambda x: A.ETHER_LONG[x])
                    w[1].selectbox("Side-chain end", ["OCH3", "OH"], key=f"c_u_{Lb}_end",
                                   format_func=lambda x: A.END[x],
                                   help="Default when unstated: OCH₃ for ester side chains, OH for ether side chains.")
                w = st.columns(2)
                w[0].number_input("Units per chain", 0, 1000, key=f"c_u_{Lb}_count", disabled=explicit,
                                  help="Set to 0 to remove this unit." + (" Locked: the sequence is given explicitly." if explicit else ""))
                if k in ("ester_peg", "ether_peg"):
                    w[1].number_input("EO units per side chain", 1, 500, key=f"c_u_{Lb}_eo")
    md("<div class='eyebrow' style='margin-top:1rem'>Architecture</div>")
    c = st.columns(2, gap="large")
    with c[0]:
        prow("Number of chains", "n_chains", prov, edited).number_input("Chains", 1, 100, key="c_nch", label_visibility="collapsed")
        seq_opts = ["random", "alternating", "block", "gradient"] + (["explicit"] if explicit else [])
        prow("Sequence", "sequence", prov, edited).selectbox(
            "Sequence", seq_opts, key="c_seq", label_visibility="collapsed",
            format_func=lambda x: {"random": "Random", "alternating": "Alternating", "block": "Block (in the order listed)",
                                   "gradient": "Gradient (side chains increase)", "explicit": "Explicit order (as interpreted)"}[x])
    with c[1]:
        r = prow("Backbone end groups (head, tail)", "end_groups", prov, edited)
        e = r.columns(2)
        e[0].selectbox("Head", ["CH3", "H"], key="c_head", label_visibility="collapsed")
        e[1].selectbox("Tail", ["CH3", "H"], key="c_tail", label_visibility="collapsed")
    md("<div class='eyebrow' style='margin-top:1rem'>Charge and counter-ions</div>")
    a_now = spec_from_widgets(a0)
    q = A.carboxylates(a_now) * int(st.session_state["c_nch"])
    c = st.columns(2, gap="large")
    with c[0]:
        prow("Counter-ion", "counterion", prov, edited).selectbox(
            "Counter-ion", ["Na+", "K+", "Ca2+", "none"], key="c_ion", label_visibility="collapsed",
            format_func=lambda x: {"Na+": "Na⁺ (sodium)", "K+": "K⁺ (potassium)", "Ca2+": "Ca²⁺ (calcium)", "none": "None — leave the system charged"}[x])
    with c[1]:
        ion = st.session_state["c_ion"]
        if ion == "none":
            txt = f"{q} carboxylates in total → net charge −{q} e (no counter-ions)."
        else:
            sym, z = A.ION[ion]
            txt = (f"{q} carboxylates in total → the builder adds {q // z} {sym} to reach 0 e." if q % z == 0 else
                   f"{q} carboxylates cannot be neutralised by {sym} (charge {z}+): the builder would refuse.")
        md(f"<div class='{'info' if ion == 'none' or q % A.ION[ion][1] == 0 else 'attn'}'>{esc(txt)}</div>")
    md("<div class='eyebrow' style='margin-top:1rem'>Box and placement</div>")
    c = st.columns(2, gap="large")
    if b == "pce":
        with c[0]:
            prow("Box padding (Å per face)", "box_padding", prov, edited).number_input(
                "Padding", 0.0, 20.0, step=0.5, key="c_pad", label_visibility="collapsed",
                help="Empty space on every side of the atoms; the validator accepts 1–5 Å (P2.10). Boundaries are periodic.")
    else:
        with c[0]:
            opts = list(surfaces)
            if st.session_state["c_surf"] not in opts:
                opts.insert(0, st.session_state["c_surf"])
            prow("Surface model", "surface.model", prov, edited).selectbox("Surface", opts, key="c_surf", label_visibility="collapsed")
            r = prow("Surface cells", "surface.supercell", prov, edited)
            r.toggle("Automatic (smallest that fits)", key="c_sauto")
            if not st.session_state["c_sauto"]:
                s = r.columns(3)
                for i in range(3):
                    s[i].number_input(f"s{i}", 1, 20, key=f"c_ss{i}", label_visibility="collapsed")
        with c[1]:
            prow("Height above the surface (Å)", "height", prov, edited).number_input(
                "Height", 0.0, 20.0, step=0.5, key="c_h", label_visibility="collapsed")
            prow("Orientation", "orientation", prov, edited).selectbox(
                "Orientation", ["flat", "as_built"], key="c_orient", label_visibility="collapsed",
                format_func=lambda x: {"flat": "Flat on the surface", "as_built": "As built"}[x])
    return spec_from_widgets(a0), edited


def summary_rows(a: dict) -> list:
    ff = A.FF[a["force_field"]]
    if a["builder"] == "minerals":
        m = a["mineral"]
        return [("System", "Cement mineral"), ("Model", m["model"]), ("Force field", ff),
                ("Supercell", " × ".join(map(str, m["supercell"])))]
    p = a["pce"]
    mons = {m["label"]: m for m in p["monomers"]}
    rows = [("System", A.polymer_type(p) + (" on a surface" if a["builder"] == "composite" else "")), ("Force field", ff),
            ("Backbone", f"{sum(c['count'] for c in p['composition'])} units per chain"),
            ("Composition", "<br>".join(f"{c['count']} × {esc(A.unit_name(mons[c['label']]))}" for c in p["composition"])),
            ("Chains", p["n_chains"]), ("Sequence", p["sequence"]["mode"]), ("End groups", " / ".join(p["end_groups"])),
            ("Counter-ion", A.ION[p["counterion"]][0] if p.get("counterion") else "none")]
    if a["builder"] == "pce":
        rows.append(("Box padding", f"{p.get('box_padding') if p.get('box_padding') is not None else 2.0:g} Å"))
    else:
        s = a["surface"]
        rows += [("Surface", s["model"]), ("Surface cells", s["supercell"] if s["supercell"] == "auto" else " × ".join(map(str, s["supercell"]))),
                 ("Placement", f"{a.get('height') or 3.0:g} Å, {(a.get('orientation') or 'flat').replace('_', ' ')}")]
    return rows


def kv_html(rows: list) -> str:
    return "<div class='kv'>" + "".join(f"<div class='k'>{esc(k)}</div><div class='v'>{v if '<br>' in str(v) else esc(v)}</div>"
                                        for k, v in rows) + "</div>"


# --------------------------------------------------------------------------------------------- generation
def generate(text: str, meta: dict):
    """Run the frozen agent on `text` (or replay a saved run offline) with a live progress panel."""
    with st.container(key="cardaccent_progress"):
        card_head("", "Generating your molecular structure", "Each stage is marked done only when the agent's trace records it.")
        box = st.empty()
        if not st.session_state.get("offline"):
            out = os.path.join(ROOT, "runs", "requests", "web_" + _dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
            holder = {}

            def work():
                try:
                    holder["r"] = AgentSystem()({"id": "request", "input": text}, out)
                except BaseException as e:            # SystemExit on missing credentials included
                    holder["err"] = f"{type(e).__name__}: {e}"
            th = threading.Thread(target=work, daemon=True)
            t0 = time.time()
            th.start()
            while th.is_alive():
                box.markdown(progress_html(events(out), time.time() - t0), unsafe_allow_html=True)
                time.sleep(0.5)
            if "err" in holder:
                box.empty()
                st.error("The agent could not run: " + holder["err"])
                return
        else:
            out = recorded().get(text)
            if not out:
                box.empty()
                if not HAS_KEY:
                    st.info("This copy of AtomForge has no API key, so it replays the saved results of the example requests "
                            "above instead of building new ones. Choose one of the examples to see a full build.")
                    return
                st.info("Offline mode replays saved results, and there is none for this exact request. Choose an example, "
                        "or turn offline mode off in Settings.")
                return
            ev = events(out)
            for k in range(1, len(ev) + 1):
                box.markdown(progress_html(ev[:k]), unsafe_allow_html=True)
                time.sleep(0.25)
    if meta and not st.session_state.get("offline"):
        json.dump(meta, open(os.path.join(out, "web_request.json"), "w"), indent=1)
    elif meta:
        st.session_state.setdefault("run_meta", {})[out] = meta        # a replay: never write into a saved run
    st.session_state["last_run"] = out
    st.session_state["view"] = "result"
    st.rerun()


# --------------------------------------------------------------------------------------------- result
def result_view(run_dir: str):
    ev = events(run_dir)
    stop = next((e for e in reversed(ev) if e["event"] == "stop"), None)
    if not stop:
        st.warning("This run did not finish.")
        return
    meta = (st.session_state.get("run_meta") or {}).get(run_dir) or {}
    if not meta and os.path.exists(os.path.join(run_dir, "web_request.json")):
        meta = json.load(open(os.path.join(run_dir, "web_request.json")))
    builds = [e for e in ev if e["event"] == "tool" and e["name"] == "build_data_file" and (e.get("result") or {}).get("ok")]
    reply = next((" ".join(b["text"] for b in e["content"] if b.get("type") == "text")
                  for e in reversed(ev) if e["event"] == "response"
                  and any(b.get("type") == "text" and b.get("text", "").strip() for b in e["content"])), "")
    accepted = str(stop.get("stop", "")).startswith("accepted")
    data_file = os.path.join(run_dir, stop["data_file"]) if stop.get("data_file") else None

    if not (accepted and builds and data_file):
        declined = "declined" in str(stop["stop"])
        with st.container(key="card_declined"):
            md(f"<span class='badge warn'>{'Declined' if declined else 'Not accepted'} · no file written</span>"
               f"<p class='note' style='margin-top:.7rem'>AtomForge does not substitute a different system for a request "
               f"its builders cannot make, and it never delivers a file that failed validation.</p>")
            if reply:
                md("<div class='eyebrow' style='margin-top:.6rem'>The agent's explanation</div>")
                st.markdown(reply)
            rep = os.path.join(run_dir, "REPORT.md")
            if os.path.exists(rep):
                st.download_button("Download the attempt report (REPORT.md)", open(rep, "rb").read(), file_name="REPORT.md")
        technical(run_dir, ev, None)
        return

    last = builds[-1]
    spec = to_builder_spec({**last["input"], "notes": ""})
    facts = last["result"]["facts"]
    n_att = len(stop.get("attempts") or []) or 1
    left, right = st.columns([2.15, 1], gap="large")
    with left:
        components.html(viewer_html(data_file, 700), height=712)
        md(f"<div class='desc'>{esc(A.describe_built(spec, facts))}</div>")
        if meta.get("config"):
            diffs = spec_diff(spec, to_builder_spec({**meta["config"], "notes": ""}))
            if diffs:
                md("<div class='attn'><b>Differs from your configuration:</b> " + "; ".join(esc(t) for _, t in diffs) + "</div>")
            else:
                md("<div class='info'>✓ The generated structure matches the configuration you reviewed.</div>")
        assumptions_card(spec, meta, reply)
    with right:
        with st.container(key="cardaccent_status"):
            md(f"<div class='status'><span class='ico'>✓</span><div><div class='big'>Validated — ready for download</div>"
               f"<div class='faint'>Every Tier 0–3 check passed</div></div></div>"
               f"<div class='meta'><div><div class='k'>Attempts</div><div class='v'>{n_att}</div></div>"
               f"<div><div class='k'>Total time</div><div class='v'>{float(stop.get('wall_s', 0)):.0f} s</div></div>"
               f"<div><div class='k'>Builder</div><div class='v'>{esc({'pce': 'PCE', 'minerals': 'Mineral', 'composite': 'Surface composite'}[spec['builder']])}</div></div>"
               f"<div><div class='k'>Force field</div><div class='v'>{esc(A.FF[spec['force_field']])}</div></div></div>")
            st.download_button("⬇  Download LAMMPS data file", open(data_file, "rb").read(), file_name="system.data",
                               width="stretch", type="primary")
            st.download_button("Builder specification (JSON)", json.dumps(spec, indent=1), file_name="spec.json",
                               width="stretch")
        with st.container(key="card_summary"):
            md("<div class='eyebrow'>Molecular system</div>")
            box = facts["box_A"]
            tilt = box.get("tilt_xy_xz_yz") or [0, 0, 0]
            n_chains = (spec.get("pce") or spec).get("n_chains") if spec["builder"] != "minerals" else None
            rows = [("System type", {"pce": "PCE superplasticiser", "minerals": "Cement mineral", "composite": "PCE on a mineral surface"}[spec["builder"]]),
                    ("Force field", A.FF[spec["force_field"]]), ("Atoms", f"{facts['atoms']:,}"), ("Atom types", facts.get("atom_types")),
                    ("Bonds", f"{facts.get('bonds', 0):,}"), ("Angles", f"{facts.get('angles', 0):,}"),
                    ("Dihedrals", f"{facts.get('dihedrals', 0):,}"), ("Impropers", f"{facts.get('impropers', 0):,}"),
                    ("Molecules", facts.get("molecule_ids"))]
            if n_chains:
                rows.append(("PCE chains", n_chains))
            rows += [("Net charge", f"{facts['net_charge_e']:+g} e"),
                     ("Box", " × ".join(f"{x:.2f}" for x in box["lengths"]) + " Å" + (" (triclinic)" if any(abs(t) > 1e-9 for t in tilt) else "")),
                     ("Elements", " · ".join(f"{e} {n:,}" for e, n in sorted(facts.get("elements", {}).items(), key=lambda x: -x[1])))]
            md(kv_html([(k, v) for k, v in rows if v not in (None, "")]))
        with st.container(key="card_validation"):
            md("<div class='eyebrow'>Validation</div>")
            checks = tier_checks(data_file, json.dumps(spec))
            last_val = next((e for e in reversed(ev) if e["event"] == "validation" and e.get("passed")), None)
            for t, name, sub in TIERS:
                if t < 3:
                    cs = [c for c in checks if c["tier"] == t]
                    bad = [c for c in cs if c["verdict"] == "FAIL"]
                    other = [c for c in cs if c["verdict"] in ("NOT_CALIBRATED", "NOT_EVALUATED")]
                    cls, ic = ("bad", "✕") if bad else ("warn", "!") if other else ("ok", "✓")
                    count = f"{len(cs) - len(bad) - len(other)}/{len(cs)} passed"
                else:
                    cls, ic = ("ok", "✓") if last_val else ("na", "–")
                    count = "passed" if last_val else "not run"
                colour = {"ok": "green", "bad": "red", "warn": "orange", "na": "gray"}[cls]
                with st.expander(f":{colour}[{ic}]  Tier {t} · {name} — {count}", expanded=False):
                    st.caption(sub)
                    if t < 3:
                        st.dataframe([{"": {"PASS": "✓", "FAIL": "✕", "NOT_APPLICABLE": "n/a"}.get(c["verdict"], "!"),
                                       "Property": c["property"], "Check": c["name"], "Message": c["message"][:160]} for c in cs],
                                     hide_index=True, width="stretch", height=min(38 + 35 * len(cs), 320))
                    else:
                        st.markdown("LAMMPS read the file (`read_data … nocoeff`), then ran it with the full force field "
                                    "(`run 0`, finite energy, warning policy) on this machine's LAMMPS build.")
    technical(run_dir, ev, spec)


def assumptions_card(spec: dict, meta: dict, reply: str):
    with st.container(key="card_assumptions"):
        card_head("", "Assumptions and molecular interpretation")
        if meta.get("config") and meta.get("provenance") is not None:
            prov = {k: tuple(v) for k, v in meta["provenance"].items()}
            edited = set(meta.get("edited") or [])
            a = meta["config"]
            rows = []
            for key, label, value in parameter_values(a):
                src = "edited" if key in edited else (prov.get(key) or (None, ""))[0]
                note = "" if key in edited else (prov.get(key) or (None, ""))[1]
                rows.append(f"<tr><td class='k'>{esc(label)}</td><td>{esc(value)}{src_badge(src)}</td><td class='n'>{esc(note)}</td></tr>")
            md("<p class='note'>Where each value of the configuration came from. Values marked <b>AI inferred</b> were "
               "read from loose wording; <b>Builder default</b> values were not in the request.</p>"
               f"<table class='atable'>{''.join(rows)}</table>")
        else:
            defaults = A.builder_defaults(spec)
            if defaults:
                md("<p class='note'>Values in this structure that equal the builders' documented defaults. They may or "
                   "may not have been stated in the request; the agent's own account is below.</p><table class='atable'>"
                   + "".join(f"<tr><td class='k'>{esc(k)}</td><td>{esc(v)}{src_badge('default')}</td></tr>" for k, v in defaults)
                   + "</table>")
            else:
                md("<p class='note'>No builder defaults apply to this structure.</p>")
        if reply:
            with st.expander("The agent's full explanation"):
                st.markdown(reply)


def parameter_values(a: dict) -> list:
    """[(param key, label, value)] for the assumptions table."""
    out = [("force_field", "Force field", A.FF[a["force_field"]])]
    if a["builder"] == "minerals":
        m = a["mineral"]
        return out + [("mineral.model", "Model", m["model"]), ("mineral.supercell", "Supercell", " × ".join(map(str, m["supercell"])))]
    p = a["pce"]
    counts = {c["label"]: c["count"] for c in p["composition"]}
    for m in p["monomers"]:
        Lb, k = m["label"], m["kind"]
        nm = A.unit_name(m, short=True)
        out.append((f"unit.{Lb}.count", f"{nm} — units per chain", counts.get(Lb, 0)))
        if k in ("ester_peg", "ether_peg"):
            out.append((f"unit.{Lb}.eo_units", f"{nm} — EO units", m.get("eo_units")))
            out.append((f"unit.{Lb}.end", f"{nm} — side-chain end", A.END[m.get("end") or "OH"]))
        else:
            out.append((f"unit.{Lb}.deprotonated", f"{nm} — protonation", A.unit_name(m).split("(", 1)[-1].rstrip(")")))
    ion = p.get("counterion")
    out += [("n_chains", "Number of chains", p["n_chains"]), ("sequence", "Sequence", p["sequence"]["mode"]),
            ("end_groups", "Backbone end groups", " / ".join(p["end_groups"])),
            ("counterion", "Counter-ion", A.ION[ion][0] if ion else "none")]
    if a["builder"] == "pce":
        out.append(("box_padding", "Box padding", f"{p.get('box_padding') if p.get('box_padding') is not None else 2.0:g} Å"))
    else:
        s = a["surface"]
        out += [("surface.model", "Surface", s["model"]),
                ("surface.supercell", "Surface cells", "auto" if s["supercell"] == "auto" else " × ".join(map(str, s["supercell"]))),
                ("height", "Height", f"{a.get('height') or 3.0:g} Å"), ("orientation", "Orientation", a.get("orientation") or "flat")]
    return out


def technical(run_dir: str, ev: list, spec):
    with st.expander("Technical execution details"):
        model = next((e.get("model") for e in ev if e["event"] == "response" and e.get("model")), MODEL)
        md(kv_html([("Run folder", os.path.relpath(run_dir, ROOT)), ("Trace", "trace.jsonl (every model call, tool call and validation)"),
                    ("Model", model), ("Agent", "frozen v1.0 (loop-v2)")]))
        st.markdown("")
        for line in log_lines(ev):
            st.markdown(f"- {line}")
        if spec:
            st.code(json.dumps(spec, indent=1), language="json")


# --------------------------------------------------------------------------------------------- pages
def page_build():
    S = st.session_state
    if S.get("view") == "result" and S.get("last_run"):
        ev = events(S["last_run"])
        text = ev[0]["input"].strip() if ev else ""
        c = st.columns([5, 1.2, 1.1], vertical_alignment="center")
        c[0].markdown(f"<div class='eyebrow'>Request</div><div class='note' style='font-size:.92rem;color:{P['text']}'>"
                      f"{esc(text[:400])}{'…' if len(text) > 400 else ''}</div>", unsafe_allow_html=True)
        if c[1].button("← Edit request", width="stretch"):
            S["view"] = "compose"
            if text and not S.get("request"):
                S["request"] = text
            st.rerun()
        if c[2].button("New request", width="stretch"):
            reset_analysis()
            S["request"] = ""
            S["view"] = "compose"
            S.pop("last_run", None)
            st.rerun()
        md("<div style='height:.8rem'></div>")
        result_view(S["last_run"])
        return

    page_header("Build", "Build a <span>molecular system</span>.",
                "Describe a PCE superplasticiser, a cement mineral or a polymer–cement interface in your own words, or "
                "start from an example. Every file is validated — up to and including LAMMPS — before you download it.")

    analysis = S.get("analysis")
    has_cfg = bool(analysis and analysis.get("ok") and analysis["result"].get("buildable"))
    stage = 3 if has_cfg else 1 if analysis else 0
    names = ["Describe", "Refine", "Configure", "Generate", "Visualise & download"]
    md("<div class='journey'>" + "<span class='arrow'>›</span>".join(
        f"<span class='j {'done' if i < stage else 'now' if i == stage else ''}'><b>{'✓' if i < stage else i + 1}</b>{n}</span>"
        for i, n in enumerate(names)) + "</div>")

    # 1 · describe
    with st.container(key="card_describe"):
        card_head(1, "Describe your molecular system",
                  "Tell us what you want to simulate. You can describe the polymer, backbone composition, side chains, "
                  "force field and counter-ions in your own words.")
        md("<div class='eyebrow'>Start from an example · each picture is the structure AtomForge built for it</div>")
        ex = st.columns(len(EXAMPLES), gap="small")
        for i, (col, (title, desc, img, text)) in enumerate(zip(ex, EXAMPLES)):
            with col.container(key=f"excard_{i}"):
                st.image(os.path.join(HERE, "assets", "examples", f"{img}.png"), width="stretch")
                md(f"<div class='ex-t'>{esc(title)}</div><div class='ex-d'>{esc(desc)}</div>")
                st.button("Use this request", key=f"ex_{i}", width="stretch", help=text, on_click=set_request, args=(text,))
        md("<div style='height:.6rem'></div>")
        request = st.text_area("Your request", key="request", height=130, label_visibility="collapsed", placeholder=PLACEHOLDER,
                               max_chars=3000)
        text = (request or "").strip()
        b = st.columns([1.3, 1.15, 0.8, 2.2], vertical_alignment="center")
        refine = b[0].button("✦  Refine with the assistant", type="primary", disabled=not text, width="stretch",
                             help="Shows how the request is read, what is assumed, and lets you adjust every parameter.")
        direct = b[1].button("Generate as written", disabled=not text, width="stretch",
                             help="Send the request to the agent unchanged.")
        b[2].button("Clear", type="tertiary", width="stretch", on_click=set_request, args=("",))
        b[3].markdown(f"<div class='faint' style='text-align:right'>{len(request or '')} / 3000 characters</div>",
                      unsafe_allow_html=True)
    if S.pop("refine_now", False) and text:
        refine = True
    if refine and text:
        reset_analysis()
        if S.get("offline"):
            res = A.cached(text)
            if not res:
                if not HAS_KEY:
                    st.info("This copy of AtomForge has no API key, so the assistant can only show its saved analysis of the "
                            "example requests. Try the “loosely worded request” example.")
                    return
                st.info("Offline mode can only show saved analyses, and there is none for this exact request. Turn offline "
                        "mode off in Settings to use the assistant.")
                return
        else:
            with st.spinner("The assistant is reading your request…"):
                try:
                    res = A.analyse(text)
                except Exception as e:     # network, credentials, API errors: shown, never fatal
                    st.error(f"The assistant could not run: {type(e).__name__}: {str(e)[:300]}")
                    return
        res["original"] = text
        if res.get("ok") and res["result"].get("buildable"):
            res["init"] = widget_values(res["result"]["spec"])
            for k, v in res["init"].items():
                S[k] = v
        S["analysis"] = res
        st.rerun()
    if direct and text:
        generate(text, {"source": "as written", "original": text, "final": text})
        return

    if not analysis:
        bottom_sections()
        return
    if analysis.get("original") != text:
        md("<div class='attn'>Your request has changed since the assistant read it. Refine it again to update the "
           "suggestion and the configuration.</div>")

    # 2 · refine
    result = analysis.get("result") or {}
    with st.container(key="cardaccent_assistant"):
        card_head(2, "Assistant suggestion",
                  "A suggested interpretation, not a correction. Your explicit values are kept; anything the assistant "
                  "had to assume is marked so you can confirm or change it.")
        if not analysis.get("ok"):
            md("<div class='attn'>The assistant's answer could not be used: " + esc("; ".join(analysis.get("problems") or ["unknown problem"]))
               + ". You can still generate the request as written.</div>")
            return
        if not result.get("buildable"):
            md(f"<span class='badge warn'>Outside what AtomForge can build</span><p class='note' style='margin-top:.6rem'>"
               f"{esc(result.get('out_of_scope_reason') or '')}</p><p class='faint'>Supported: PCE superplasticisers of any "
               f"architecture, INTERFACE FF cement minerals and PCE on mineral surfaces, in CVFF-INTERFACE or PCFF-INTERFACE.</p>")
            st.button("Dismiss", on_click=reset_analysis)
            return
        a_cfg = spec_from_widgets(result["spec"])
        rendered = A.render_prompt(a_cfg)
        if not S.get("sugg_custom"):
            S["sugg_text"] = rendered
        c = st.columns(2, gap="medium")
        with c[0]:
            md("<div class='eyebrow'>Your original request</div>"
               f"<div class='quote'>{esc(analysis['original'])}</div>")
        with c[1]:
            md("<div class='eyebrow'>Suggested request · editable</div>")
            st.text_area("Suggested request", key="sugg_text", height=150, label_visibility="collapsed",
                         on_change=lambda: S.__setitem__("sugg_custom", True))
        if S.get("sugg_custom") and S.get("sugg_text", "").strip() != rendered:
            md("<div class='attn'>You edited the suggested text by hand, so the configuration below may no longer match it. "
               "Generation will use your text.</div>")
            r = st.columns([1, 1, 3])
            if r[0].button("Reset to configuration"):
                S["sugg_custom"] = False
                st.rerun()
            r[1].button("Re-analyse my text", on_click=reanalyse_suggestion)
        with st.expander("What changed", expanded=True):
            md(f"<div class='diff'>{diff_html(analysis['original'], S['sugg_text'])}</div>"
               f"<div class='faint' style='margin-top:.4rem'><span style='color:{P['ins']}'>Green</span> = added or made "
               f"explicit · <span style='color:{P['del']}'>red</span> = replaced wording.</div>")
        prov = A.parameters(result)
        amb = A.ambiguities(result)
        inferred = [(k, n) for k, (s_, n) in prov.items() if s_ == "inferred"]
        if amb or result.get("missing") or inferred:
            md("<div class='eyebrow' style='margin-top:.8rem'>Needs your attention</div>")
            for issue, chosen, alts in amb:
                md(f"<div class='attn'><b>{esc(issue)}</b> — read as: {esc(chosen)}"
                   + (f"<div class='alt'>Alternatives: {esc(' · '.join(alts))}</div>" if alts else "") + "</div>")
            for m in result.get("missing") or []:
                md(f"<div class='attn'>Not specified: {esc(m)}</div>")
        r = st.columns([1.2, 1, 3])
        r[0].button("Use as my request", help="Copy the suggested text into the request box above.", on_click=use_suggestion)
        r[1].button("Keep my original", help="Discard the suggestion and the configuration.", on_click=reset_analysis)

    # 3 · configure
    with st.container(key="card_configure"):
        card_head(3, "Configure the parameters",
                  "Only the parameters this system uses. Each shows where its value came from: "
                  f"{src_badge('stated')} {src_badge('inferred')} {src_badge('default')} {src_badge('edited')}")
        a_cfg, edited = config_panel(result["spec"], prov)

    # 4 · review and generate
    problems = A.spec_problems(a_cfg)
    final_text = S["sugg_text"] if S.get("sugg_custom") else A.render_prompt(a_cfg)
    with st.container(key="cardaccent_review"):
        card_head(4, "Review and generate")
        c = st.columns([1.35, 1], gap="large")
        with c[0]:
            md(kv_html(summary_rows(a_cfg)))
        with c[1]:
            n_inf = sum(1 for k, (s_, _) in prov.items() if s_ == "inferred" and k not in edited)
            if problems:
                for p_ in problems:
                    md(f"<div class='issue'><div class='p'>Conflict</div><div class='m'>{esc(p_)}</div></div>")
            if n_inf or amb:
                md(f"<div class='attn'>{n_inf} inferred value{'s' if n_inf != 1 else ''} and {len(amb)} "
                   f"ambiguit{'ies' if len(amb) != 1 else 'y'} — review them above if they matter for your study.</div>")
            if not problems and not (n_inf or amb):
                md("<div class='info'>Every value is either stated by you or a documented default.</div>")
            md("<p class='faint'>The agent receives the suggested request text; the result page compares what it built "
               "with this configuration.</p>")
            go = st.button("Generate molecular structure  →", type="primary", width="stretch", disabled=bool(problems))
    if go:
        meta = {"source": "assistant", "original": analysis["original"], "final": final_text, "config": a_cfg,
                "provenance": {k: list(v) for k, v in prov.items()}, "edited": sorted(edited),
                "ambiguities": [list(x) for x in amb], "assistant": analysis.get("version"), "text_edited": bool(S.get("sugg_custom"))}
        generate(final_text, meta)
    bottom_sections()


def bottom_sections():
    S = st.session_state
    runs = recent_runs()
    if runs:
        with st.expander(f"Recent generations ({len(runs)})"):
            for d, text, stop, ts in runs:
                c = st.columns([0.25, 5, 1, 0.8, 0.8], vertical_alignment="center")
                ok = stop.startswith("accepted")
                c[0].markdown(f"<span style='color:{OK if ok else WARN}'>{'✓' if ok else '⏹'}</span>", unsafe_allow_html=True)
                c[1].markdown(f"<div class='recent'>{esc(text[:150])}{'…' if len(text) > 150 else ''}</div>", unsafe_allow_html=True)
                c[2].markdown(f"<div class='recent'><span class='when'>{ago(ts)}</span></div>", unsafe_allow_html=True)
                if c[3].button("Open", key=f"open_{d}"):
                    S["last_run"], S["view"] = d, "result"
                    st.rerun()
                c[4].button("Reuse", key=f"reuse_{d}", help="Put this request in the box above.", on_click=set_request, args=(text,))
    s = perf_stats()
    parts = []
    if "test" in s:
        parts.append(f"<b>{s['test'][0]}/{s['test'][1]}</b> held-out test runs correct")
    if "caught" in s:
        parts.append(f"<b>{s['caught'][0]}/{s['caught'][1]}</b> corrupted files caught")
    if "properties" in s:
        parts.append(f"<b>{s['properties']}</b> properties checked")
    if "latency" in s:
        parts.append(f"mean time <b>≈ {s['latency']:.0f} s</b> per file")
    if parts:
        md("<div class='strip'><span>Technical information</span>" + "".join(f"<span>{p}</span>" for p in parts) + "</div>")


def page_validate():
    S = st.session_state
    page_header("Validate", "Validate a <span>LAMMPS data file</span>.",
                "Check any LAMMPS data file — from AtomForge, EMC, Materials Studio, msi2lmp or written by hand — in four "
                "tiers, up to and including LAMMPS itself. Files are checked on the computer running AtomForge and are "
                "sent nowhere else.")
    matrix = {}
    mpath = os.path.join(ROOT, "docs", "validator_matrix.csv")
    if os.path.exists(mpath):
        matrix = {r["id"]: r for r in csv.DictReader(open(mpath))}
    left, right = st.columns([1, 1.55], gap="large")
    with left:
        with st.container(key="card_vinput"):
            card_head(1, "Choose a file")
            S.setdefault("v_src", "Example files")         # set via session state: no default= (it is kept across pages)
            src = st.segmented_control("Source", ["Example files", "Upload a file"], key="v_src",
                                       label_visibility="collapsed")
            path, cfg, row = None, None, None
            if src == "Upload a file":
                up = st.file_uploader("LAMMPS data file", label_visibility="collapsed", type=None,
                                      help="A LAMMPS data file as read by read_data (any extension, plain text).")
                md("<p class='faint'>Plain-text LAMMPS data files (<code>.data</code>, <code>.lmp</code>, <code>.txt</code> …). "
                   "Declare what the file should be: the validator checks it against that declaration.</p>")
                confs = sorted(os.path.basename(p) for p in glob.glob(os.path.join(ROOT, "configs", "*.yaml")))
                conf = st.selectbox("System family and force field", confs, format_func=lambda c: CONFIG_NAMES.get(c, c),
                                    index=confs.index("interface_pcff_pce.yaml") if "interface_pcff_pce.yaml" in confs else 0,
                                    help="The declared validation configuration (configs/*.yaml): units, atom style, styles, "
                                         "boundary and policies.")
                shape = st.selectbox("Box shape", ["config", "orthogonal", "triclinic"],
                                     format_func=lambda x: {"config": "As in the configuration", "orthogonal": "Orthogonal",
                                                            "triclinic": "Triclinic (tilted cell)"}[x],
                                     help="Crystal unit cells are usually triclinic; PCE boxes and rectangular cells orthogonal.")
                if up is not None:
                    path = os.path.join(ROOT, "runs", "uploads", os.path.basename(up.name))
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as fh:
                        fh.write(up.getbuffer())
                    cfg = load_config(declared=os.path.join("configs", conf),
                                      overrides={"declared": {"box_kind": shape}} if shape != "config" else None)
            else:
                choice = st.radio("Example", [f[0] for f in CHECK_FILES], key="v_example", label_visibility="collapsed")
                _, fname, note = next(f for f in CHECK_FILES if f[0] == choice)
                path = os.path.join(ROOT, "web", "examples", fname)
                cfg = config_for(path)
                row = matrix.get(fname[:-5])
                md(f"<div class='info'>{esc(note)}</div>")
            if path:
                md(f"<p class='faint'>Selected: <code>{esc(os.path.basename(path))}</code></p>")
            tier3 = st.toggle("Run LAMMPS as well (Tier 3)", value=LAMMPS_OK, disabled=not LAMMPS_OK,
                              help=("LAMMPS is not installed on this machine, so Tier 3 is skipped; Tiers 0 to 2 still run. "
                                    if not LAMMPS_OK else "") + "Runs read_data and run 0 with the full force "
                              "field on this machine's LAMMPS build. Takes a few seconds.")
            if st.button("Validate file  →", type="primary", width="stretch", disabled=not path):
                with st.spinner("Checking the file…"):
                    S["check"] = (path, validate(path, cfg, run_tier3=tier3), row)
    with right:
        chk = S.get("check")
        if not chk or chk[0] != path:
            with st.container(key="card_vempty"):
                card_head("", "How to read the result")
                md("<p class='note'>Choose a file and press <b>Validate file</b>. The result compares <b>LAMMPS on its own</b> "
                   "with <b>this validator</b>. The four corrupted examples are files that LAMMPS reads and runs "
                   "<b>without any error or warning</b>; the validator rejects each one and says why.</p>")
                md("<div class='steps4'>" + "".join(f"<div><b>Tier {t} · {esc(n)}</b>{esc(s)}</div>" for t, n, s in TIERS) + "</div>")
            return
        _, res, row = chk
        fails = [c for c in res.checks if c.verdict == "FAIL"]
        incomplete = [c for c in res.checks if c.verdict in ("NOT_CALIBRATED", "NOT_EVALUATED")]
        # Only Tier 3 left out because this machine has no LAMMPS (e.g. a hosted copy): say so plainly. It is still not
        # counted as a pass: the wording names the tiers that did run.
        only_t3 = bool(incomplete) and not fails and not LAMMPS_OK and all(c.tier == 3 for c in incomplete)
        n_run = len(res.checks) - len(incomplete)
        lam = LAMMPS_ALONE.get((row or {}).get("lammps_alone", ""), None)
        if row and row.get("kind") == "positive":
            lam = ("Runs", "A correct file runs normally.")
        with st.container(key="card_vresult"):
            if fails:
                md(f"<span class='badge bad'>✕ Failed validation · {len(fails)} check{'s' if len(fails) != 1 else ''}</span>")
            elif only_t3:
                md(f"<span class='badge ok'>✓ Tiers 0–2 passed · Tier 3 (LAMMPS) not run on this server</span>")
            elif incomplete:
                md(f"<span class='badge warn'>! Incomplete · {len(incomplete)} check{'s' if len(incomplete) != 1 else ''} not evaluated</span>")
            else:
                md(f"<span class='badge ok'>✓ Valid · all {len(res.checks)} checks passed</span>")
            lam_html = (f"<div class='card'><div class='h'>LAMMPS on its own</div><div class='big' style='color:{WARN if lam and lam[0].startswith('Runs') and fails else P['text']}'>"
                        f"{esc(lam[0])}</div><div class='sub'>{esc(lam[1])}</div></div>" if lam else
                        "<div class='card'><div class='h'>LAMMPS on its own</div><div class='big'>—</div>"
                        "<div class='sub'>Measured only for the example files.</div></div>")
            val_html = (f"<div class='card'><div class='h'>This validator</div><div class='big' style='color:{OK}'>✓ Passed</div>"
                        f"<div class='sub'>All {len(res.checks)} checks passed.</div></div>" if not fails and not incomplete else
                        f"<div class='card'><div class='h'>This validator</div><div class='big' style='color:{OK}'>✓ Passed Tiers 0–2</div>"
                        f"<div class='sub'>All {n_run} checks of Tiers 0–2 passed. Tier 3 runs LAMMPS itself, which this server "
                        f"does not have, so it was not run.</div></div>" if only_t3 else
                        f"<div class='card'><div class='h'>This validator</div><div class='big' style='color:{WARN}'>! Incomplete</div>"
                        f"<div class='sub'>{len(res.checks) - len(incomplete)} of {len(res.checks)} passed; {len(incomplete)} not "
                        f"evaluated, which never counts as a pass.</div></div>" if not fails else
                        f"<div class='card'><div class='h'>This validator</div><div class='big' style='color:{BAD}'>✕ Rejected</div>"
                        f"<div class='sub'>{len(fails)} check{'s' if len(fails) != 1 else ''} failed — explained below.</div></div>")
            md(f"<div style='height:.8rem'></div><div class='vs'>{lam_html}{val_html}</div>")
            rows = ""
            for t, name, sub in TIERS:
                cs = [c for c in res.checks if c.tier == t]
                bad = [c for c in cs if c.verdict == "FAIL"]
                inc = [c for c in cs if c.verdict in ("NOT_CALIBRATED", "NOT_EVALUATED")]
                if not cs:
                    cls, ic, count = "na", "–", "not run"
                else:
                    cls, ic = ("bad", "✕") if bad else ("warn", "!") if inc else ("ok", "✓")
                    count = f"{len(cs) - len(bad) - len(inc)}/{len(cs)} passed" + (f" · {len(bad)} failed" if bad else "") + \
                            (f" · {len(inc)} not evaluated" if inc else "")
                rows += (f"<div class='tierrow'><span class='ic {cls}'>{ic}</span><div><div class='t'>Tier {t} · {esc(name)}</div>"
                         f"<div class='s'>{esc(sub)}</div></div><span class='c'>{esc(count)}</span></div>")
            md(rows)
            if (res.lammps or {}).get("errors"):
                md("<div class='eyebrow' style='margin-top:.7rem'>LAMMPS errors</div>")
                for line in res.lammps["errors"][:4]:
                    md(f"<div class='issue'><div class='m mono'>{esc(line[:240])}</div></div>")
            if fails:
                md("<div class='eyebrow' style='margin-top:.8rem'>What is wrong</div>")
                for c in fails[:6]:
                    md(f"<div class='issue'><div class='p'>{esc(c.property)} · {esc(c.name.replace('_', ' '))}</div>"
                       f"<div class='m'>{esc(c.message[:300])}</div></div>")
            if fails and incomplete:
                md(f"<div class='attn'>{len(incomplete)} later check{'s' if len(incomplete) != 1 else ''} not evaluated: "
                   f"a tier stops the tiers above it when it fails.</div>")
            elif only_t3:
                md(f"<div class='attn'>Tier 3 ({len(incomplete)} checks) needs LAMMPS installed, so it is skipped on this server. "
                   f"Run AtomForge on your own computer with LAMMPS to include it.</div>")
            else:
                for c in incomplete[:4]:
                    md(f"<div class='attn'><b>{esc(c.property)} · {esc(c.verdict.replace('_', ' ').lower())}</b> — {esc(c.message[:220])}</div>")
    if not (S.get("check") and S["check"][0] == path):
        return
    _, res, _ = S["check"]
    md("<div style='height:1rem'></div>")
    v, t = st.columns([1.15, 1], gap="large")
    with v:
        md("<div class='eyebrow'>Structure</div>")
        components.html(viewer_html(path, 560), height=572)
    with t:
        md(f"<div class='eyebrow'>All {len(res.checks)} checks</div>")
        rows = sorted(res.checks, key=lambda c: ({"FAIL": 0, "NOT_CALIBRATED": 1, "NOT_EVALUATED": 1}.get(c.verdict, 2), str(c.tier), c.property))
        st.dataframe([{"": {"PASS": "✓", "FAIL": "✕", "NOT_APPLICABLE": "n/a"}.get(c.verdict, "!"), "Tier": str(c.tier),
                       "Property": c.property, "Check": c.name.replace("_", " "), "Message": c.message[:200]}
                      for c in rows], width="stretch", hide_index=True, height=560,
                     column_config={"": st.column_config.TextColumn(width=36), "Tier": st.column_config.TextColumn(width=44),
                                    "Property": st.column_config.TextColumn(width=70), "Message": st.column_config.TextColumn(width="large")})


def page_about():
    page_header("About", "About <span>AtomForge</span>.",
                "AtomForge is an AI-assisted molecular structure generation and validation platform for molecular-dynamics "
                "simulations with LAMMPS. Describe a system in natural language, configure its chemical parameters, and "
                "AtomForge translates the request into a structured configuration, builds the LAMMPS data file with "
                "deterministic builders, and validates its structural and physical consistency before delivering a "
                "simulation-ready file.")
    md("<div class='grid2'>"
       "<div class='icard'><div class='ih'>What is a LAMMPS data file?</div><p>A LAMMPS data file defines the molecular "
       "system a molecular-dynamics simulation starts from: the <b>atoms</b> with their coordinates, atom types, masses and "
       "charges; the <b>bonds, angles, dihedrals and impropers</b> that connect them; the <b>force-field coefficients</b> "
       "for those interactions; and the <b>simulation box</b> with its periodic dimensions. LAMMPS reads it with "
       "<code>read_data</code>.</p><p>Use the files to start simulations, study molecular conformations, investigate "
       "polymer–cement interactions and explore material properties.</p></div>"
       "<div class='icard'><div class='ih'>What it can build</div>" + kv_html([
           ("PCE superplasticisers", "Any architecture: acrylic / methacrylic acid, maleic acid, MPEG, APEG, HPEG, TPEG and "
            "VPEG side chains; any sequence; several chains; Na⁺, K⁺ or Ca²⁺"),
           ("Cement minerals", "Every INTERFACE FF 1.5 model: C3S, C3A, ettringite, monosulfate, tobermorite 11 Å and 14 Å — "
            "unit cells, supercells and surfaces"),
           ("Interfaces", "A PCE placed on a cement-mineral surface"),
           ("Force fields", "PCFF-INTERFACE (class II); CVFF-INTERFACE (class I) for PCE, C3S and C3A")]) + "</div></div>")
    md("<div class='sec-eyebrow' style='margin-top:2.2rem'>How it works</div>" + flow_html())
    md("<div class='grid2' style='margin-top:1.2rem'>"
       "<div class='icard'><div class='ih'>The request assistant</div><p>An optional helper that shows how a request is "
       "read: which values you stated, which it inferred from loose wording, and which are builder defaults. It never "
       "overrides an explicit value, and it explains instead of substituting when a request is out of scope. It is an "
       "interface helper on top of the generation pipeline, not part of it.</p></div>"
       "<div class='icard'><div class='ih'>Technical information</div>" + kv_html([
           ("Version", "AtomForge 1.0 (frozen generation pipeline v1.0)"), ("Validator", "1.0.0 — 44 properties in four tiers"),
           ("Force field", "INTERFACE FF 1.5 (CVFF- and PCFF-INTERFACE)"), ("LAMMPS", "22 Jul 2025 (Update 6), this machine"),
           ("Runs", "locally; nothing leaves this machine except the model call")]) + "</div></div>")
    about_people()
    about_references()


PEOPLE = [  # (initials, name, role, intro, link label, link); only what the owner and the faculty page state
    ("AR", "P. Aneesh Reddy", "Developer · B.Tech Civil Engineering, IIT Madras (2027)",
     "Interested in integrating AI into civil engineering. Developed AtomForge: the data-file validator, the agent that "
     "builds the files, its evaluation and this web interface.", "", ""),
    ("AP", "Adarsh P", "Supervisor · Ph.D. scholar, Department of Civil Engineering, IIT Madras",
     "Research interest: nucleation and growth of calcium silicate hydrate (C‑S‑H), the main binding phase of hydrated "
     "cement.", "", ""),
    ("AK", "Prof. Aslam Kunhi Mohamed", "Assistant Professor · BTCM division, Department of Civil Engineering, IIT Madras",
     "Research areas: molecular modelling of construction materials, cement hydration at the atomic scale, and molecular "
     "dynamics and density functional theory simulations. Ph.D., EPFL (2018).", "Faculty page",
     "https://civil.iitm.ac.in/faculty/aslam/"),
]
REFERENCES = [
    ("Force field and models", [
        ("Heinz, H., Lin, T.-J., Mishra, R.K., Emami, F.S. (2013). Thermodynamically consistent force fields for the "
         "assembly of inorganic, organic, and biological nanostructures: the INTERFACE force field. Langmuir, 29(6), "
         "1754–1765.", "https://doi.org/10.1021/la3038846"),
        ("INTERFACE FF 1.5: CVFF-INTERFACE and PCFF-INTERFACE parameters and the cement-mineral model database, from its "
         "authors (the Heinz group).", ""),
        ("Cement-mineral models and EMC-built PCE reference files: provided by Adarsh P, IIT Madras.", "")]),
    ("Simulation software", [
        ("Thompson, A.P., et al. (2022). LAMMPS – a flexible simulation tool for particle-based materials modeling at the "
         "atomic, meso, and continuum scales. Computer Physics Communications, 271, 108171.",
         "https://doi.org/10.1016/j.cpc.2021.108171"),
        ("LAMMPS documentation (22 Jul 2025 release), including read_data and the msi2lmp converter used by the builders.",
         "https://docs.lammps.org")]),
    ("Web interface", [
        ("Rego, N., Koes, D. (2015). 3Dmol.js: molecular visualization with WebGL. Bioinformatics, 31(8), 1322–1324.",
         "https://doi.org/10.1093/bioinformatics/btu829"),
        ("Streamlit, the open-source Python framework the interface is built with.", "https://streamlit.io"),
        ("Inter and JetBrains Mono typefaces (Google Fonts).", "https://fonts.google.com")]),
    ("Related work", [
        ("Holbrook, E., Verduzco, J.C., Strachan, A. (2026). Evaluating LLM-generated code for domain-specific languages: "
         "molecular dynamics with LAMMPS. arXiv:2603.20630.", "https://arxiv.org/abs/2603.20630"),
        ("Kumar, V., Rajput, S., Mausam, Krishnan, N.M.A. (2026). MDGym: Benchmarking AI agents on molecular simulations. "
         "arXiv:2605.08941.", "https://arxiv.org/abs/2605.08941"),
        ("Park, Y., Chung, Y., You, J., Kim, J., Ju, S., Han, S. (2026). An extensible agentic framework for expert-level "
         "automation of atomistic simulations. arXiv:2606.09422.", "https://arxiv.org/abs/2606.09422"),
        ("Somasundaram, R., et al. (2026). An agentic orchestration of atomistic simulations. arXiv:2607.22596.",
         "https://arxiv.org/abs/2607.22596")]),
]


def about_people():
    md("<div class='sec-eyebrow' style='margin-top:2.4rem'>The people</div><div class='pgrid'>" + "".join(
        f"<div class='pcard'><div class='av'>{ini}</div><div class='pn'>{esc(name)}</div><div class='pr'>{esc(role)}</div>"
        f"<p>{esc(intro)}</p>" + (f"<a href='{esc(href)}' target='_blank' rel='noopener'>{esc(label)} ↗</a>" if href else "") +
        "</div>" for ini, name, role, intro, label, href in PEOPLE) + "</div>")
    md("<div class='icard' style='margin-top:1.1rem'><div class='ih'>Acknowledgements</div><p>I thank my supervisor, "
       "<b>Adarsh P</b>, and <b>Prof. Aslam Kunhi Mohamed</b> for their guidance throughout this project and for the "
       "resources they made available; Adarsh P also provided the cement-mineral models and reference PCE files. "
       "I also thank the authors of INTERFACE FF and the developers of LAMMPS, 3Dmol.js and Streamlit, whose open "
       "work this project builds on.</p></div>")


def about_references():
    body = ""
    for group, refs in REFERENCES:
        body += f"<div class='rgroup'>{esc(group)}</div><ol class='refs'>" + "".join(
            f"<li>{esc(text)}" + (f" <a href='{esc(href)}' target='_blank' rel='noopener'>{esc(href.replace('https://', ''))}</a>"
                                  if href else "") + "</li>" for text, href in refs) + "</ol>"
    md(f"<div class='sec-eyebrow' style='margin-top:2.4rem'>References and resources</div><div class='icard'>{body}</div>")


def page_header(eyebrow: str, title_html: str, text: str):
    md(f"<div class='phead'><div class='sec-eyebrow'>{esc(eyebrow)}</div><div class='h' role='heading' aria-level='1'>{title_html}</div>"
       f"<p>{esc(text)}</p></div>")


FLOW = [("Understand", "AI interprets the molecular request and converts it into a structured specification.",
         '<path d="M4 6h16M4 12h10M4 18h7"/><circle cx="18" cy="16" r="3"/><path d="M20.2 18.2 22 20"/>'),
        ("Build", "Deterministic builders generate atoms, bonds, angles, dihedrals and molecular topology.",
         '<circle cx="6" cy="7" r="2.2"/><circle cx="18" cy="7" r="2.2"/><circle cx="12" cy="17" r="2.2"/>'
         '<path d="M8 7.8h8M7.2 9l3.7 6.1M16.8 9l-3.7 6.1"/>'),
        ("Validate", "A multi-tier validator checks structural consistency, physical plausibility and LAMMPS compatibility.",
         '<path d="M12 3 4.5 6v5.5c0 4.6 3.2 8.2 7.5 9.5 4.3-1.3 7.5-4.9 7.5-9.5V6Z"/><path d="m8.8 12.2 2.3 2.3 4.3-4.6"/>'),
        ("Deliver", "The validated LAMMPS data file becomes available for download.",
         '<path d="M12 4v11M7.5 10.5 12 15l4.5-4.5"/><path d="M5 19h14"/>')]


def flow_html() -> str:
    return "<div class='flow'>" + "".join(
        f"<div class='fstep reveal' style='--i:{i}'><div class='fi'><svg viewBox='0 0 24 24' fill='none' stroke='currentColor' "
        f"stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'>{icon}</svg></div><div class='fn'>0{i + 1}</div>"
        f"<div class='ft'>{t.upper()}</div><div class='fd'>{esc(d)}</div></div>" for i, (t, d, icon) in enumerate(FLOW)) + "</div>"


@st.cache_data(show_spinner=False)
def structure(name: str) -> dict:
    return json.load(open(os.path.join(HERE, "structures", f"{name}.json")))


def go(page: str):
    """Callback: change page (state, results and the request are kept); scroll to the top of the new page."""
    st.session_state["page"] = page
    st.session_state["scroll_top"] = st.session_state.get("scroll_top", 0) + 1


def page_home():
    hero = structure("pce_on_c3s")
    with st.container(key="hero"):
        md("<div class='glow g1'></div><div class='glow g2'></div>")
        left, right = st.columns([1.05, 1], gap="large", vertical_alignment="center")
        with left:
            md("<div class='h-eyebrow fade-up'><span class='dot'></span>AtomForge</div>"
               "<div class='h-title fade-up d1' role='heading' aria-level='1'><span>Engineer molecules.</span>"
               "<span class='grad'>Explore materials.</span><span>Simulate reality.</span></div>"
               "<p class='h-sub fade-up d2'>Transform natural-language molecular specifications into simulation-ready LAMMPS "
               "structures. Build complex polymer systems, explore material interfaces and validate every structure through "
               "an intelligent, multi-stage workflow.</p>")
        with right:
            with st.container(key="herovis"):
                components.html(viewer.showcase(hero, 540, bg=P["stage"], spin_speed=0.22, particles=70, box=P["accent"]), height=540)
            md(f"<div class='caption fade-up d3'>Live 3D · an actual AtomForge output: APEG-type PCE on a hydroxylated C3S (040) "
               f"surface, PCFF-INTERFACE, {hero['atoms']:,} atoms</div>")
        md("<div class='scroll-cue fade-up d3'>Scroll to explore<div class='m'></div></div>")

    with st.container(key="intro"):
        left, right = st.columns([1, 1.1], gap="large", vertical_alignment="center")
        with left:
            with st.container(key="introvis"):
                st.image(os.path.join(HERE, "assets", "examples", "intro_pce.png"), width="stretch")
            md("<div class='caption'>An MPEG-type PCE built and validated by AtomForge</div>")
        with right:
            md("<div class='reveal'><div class='sec-eyebrow'>Introduction</div>"
               "<div role='heading' aria-level='2' class='sec-title'>Where molecular intent becomes simulation-ready reality.</div>"
               "<p class='sec-text'>AtomForge connects natural-language intelligence with deterministic molecular builders "
               "and rigorous validation, helping researchers translate complex material specifications into reliable "
               "LAMMPS data files.</p><div class='chips2'><span>Natural language in</span><span>Deterministic builders</span>"
               "<span>Four-tier validation</span><span>LAMMPS-ready out</span></div></div>")

    md("<div class='sec reveal' style='text-align:center'><div class='sec-eyebrow'>How AtomForge works</div>"
       "<div role='heading' aria-level='2' class='sec-title' style='margin-left:auto;margin-right:auto'>From a sentence to a validated file, in four stages.</div>"
       "</div>" + flow_html())

    md("<div class='sec reveal' style='text-align:center;padding-bottom:1.4rem'><div class='sec-eyebrow'>Get started</div>"
       "<div role='heading' aria-level='2' class='sec-title' style='margin-left:auto;margin-right:auto'>Choose your workflow.</div></div>")
    cards = [("build", "Build", "Create molecular systems from natural language.",
              "Describe your polymer, cement mineral or interface. Configure its molecular parameters and generate a "
              "validated LAMMPS data file.", "apeg_maleic", "Start Building  →", "Build"),
             ("validate", "Validate", "Verify your molecular structures.",
              "Upload an existing LAMMPS data file and evaluate its structural integrity, physical consistency and "
              "simulation compatibility.", "c3s_supercell", "Start Validation  →", "Validate")]
    cols = st.columns(2, gap="large")
    for col, (key, title, sub, desc, struct, label, page) in zip(cols, cards):
        with col.container(key=f"landcard_{key}"):
            components.html(viewer.showcase(structure(struct), 320, bg=P["stage_card"], spin_speed=0.3, box=P["accent"]), height=320)
            md(f"<div class='lc-title'>{title}</div><div class='lc-sub'>{esc(sub)}</div><div class='lc-desc'>{esc(desc)}</div>")
            st.button(label, key=f"go_{key}", type="primary", width="stretch", on_click=go, args=(page,))
    with st.container(key="learncta"):
        c = st.columns([3, 1], vertical_alignment="center")
        c[0].markdown("<div class='lc-sub' style='margin:0'>New to LAMMPS data files?</div><div class='lc-desc' style='min-height:0;margin:0'>"
                      "A 12-step guide to the file, the force fields, the cement minerals and PCE polymers, with real examples "
                      "and a request builder.</div>", unsafe_allow_html=True)
        c[1].button("Start the guide  →", key="go_learn", width="stretch", on_click=go, args=("Learn",))
    md("<div class='foot'><span>AtomForge</span><span>LAMMPS data files for cementitious systems</span>"
       "<span>INTERFACE FF 1.5 · LAMMPS · runs locally</span></div>")


# --------------------------------------------------------------------------------------------- shell
S = st.session_state
S.setdefault("view", "compose")
# Without an API key (for example on a hosted copy) AtomForge replays saved results only: no model call can be made.
HAS_KEY = bool(os.environ.get("ANTHROPIC_API_KEY"))
if not HAS_KEY:
    S["offline"] = True
PAGES =["Home", "Build", "Validate", "Learn", "About"]
if "page" not in S:                              # a fresh visit or a reload: ?page=<name> opens that page
    S["page"] = st.query_params.get("page") if st.query_params.get("page") in PAGES else "Home"
# Streamlit drops the value of a widget that is not drawn in a run; keep the request, the configuration and the
# Validate choices while another page is shown.
for k in [k for k in S.keys() if k in ("request", "sugg_text", "v_src", "v_example") or str(k).startswith("c_")]:
    S[k] = S[k]
shown_run = st.query_params.get("show")          # ?show=<folder in runs/requests>: open a saved result directly
if shown_run and "shown" not in S:
    S["shown"] = True
    S["last_run"], S["view"], S["page"] = os.path.join(ROOT, "runs", "requests", os.path.basename(shown_run)), "result", "Build"


def nav_changed():
    if S.get("nav"):                             # clicking the selected tab again deselects it: stay on that page
        go(S["nav"])


S["nav"] = S["page"]
logo_uri = "data:image/svg+xml;utf8," + urllib.parse.quote(LOGO)
md(f"<style>.st-key-brand button {{background:url('{logo_uri}') no-repeat left center / 34px 34px !important;}}</style>")
h = st.columns([1.3, 1.4, 1.1], vertical_alignment="center")
with h[0]:
    st.button("AtomForge", key="brand", type="tertiary", on_click=go, args=("Home",), help="AtomForge home")
with h[1]:
    with st.container(key="navbar"):
        st.segmented_control("Navigation", PAGES, key="nav", label_visibility="collapsed", on_change=nav_changed)
with h[2]:
    r = st.columns([1.5, 1], vertical_alignment="center")
    offline = S.get("offline", False)
    if offline:
        pill = f"<span class='pill'><i style='background:{P['muted']}'></i>Offline · saved results</span>"
    elif os.environ.get("ANTHROPIC_API_KEY"):
        pill = f"<span class='pill'><i style='background:{OK}'></i>Connected</span>"
    else:
        pill = f"<span class='pill'><i style='background:{BAD}'></i>No API key</span>"
    r[0].markdown(f"<div style='text-align:right'>{pill}</div>", unsafe_allow_html=True)
    with r[1].popover("Settings", width="stretch"):
        st.markdown("<div class='eyebrow' style='margin:0 0 .3rem 0'>Appearance</div>", unsafe_allow_html=True)
        st.segmented_control("Appearance", ["Dark", "Light"], key="theme_choice", on_change=theme_changed,
                             format_func=lambda m: {"Dark": ":material/dark_mode: Dark", "Light": ":material/light_mode: Light"}[m],
                             label_visibility="collapsed", width="stretch")
        st.divider()
        st.toggle("Offline mode", key="offline", disabled=not HAS_KEY,
                  help="Replays saved results and assistant analyses. Needs no internet connection.")
        st.caption("Generation uses the model in config.yaml through the API key of this terminal." if HAS_KEY else
                   "No API key on this machine: new builds are off, and the saved results of the examples are replayed.")
md("<div class='rule'></div>")
# Browser history: every page change adds an entry (?page=<name>), so Back and Forward move between pages and a
# reload reopens the same page. Streamlit has no history support of its own, so a small script in the (same-origin)
# parent window listens for Back/Forward and clicks the matching navigation tab.
components.html(f"""<script>/* {S["page"]} {S.get("scroll_top", 0)} */
const w = window.parent, page = {json.dumps(S["page"])};
if (!w.__afHistory) {{
  w.__afHistory = true;
  w.history.replaceState({{afPage: page}}, "", "?page=" + page);
  // created in the parent window's own context: this frame is replaced on every page change
  new w.Function(`window.addEventListener("popstate", (e) => {{
    const target = (e.state && e.state.afPage) || "Home";
    const tab = [...document.querySelectorAll(".st-key-navbar button")].find(b => b.innerText.trim() === target);
    if (tab) {{ window.__afFromHistory = true; tab.click(); }}
  }});`)();
}} else if (w.__afFromHistory) {{
  w.__afFromHistory = false;                    // this page change came from Back/Forward: no new entry
}} else if (!w.history.state || w.history.state.afPage !== page) {{
  w.history.pushState({{afPage: page}}, "", "?page=" + page);
}}
{"const m = w.document.querySelector('section.stMain') || w.document.querySelector('[data-testid=stMain]'); if (m) m.scrollTo(0, 0);" if S.get("scroll_top") else ""}
</script>""", height=0)

def use_request(text: str):
    """Callback (Learn): put a composed request in the Build box and open Build."""
    set_request(text)
    S["view"] = "compose"
    go("Build")


if S["page"] == "Validate":
    page_validate()
elif S["page"] == "Learn":
    learn.render({"P": P, "WARN": WARN, "md": md, "esc": esc, "go": go, "use_request": use_request,
                  "catalogue": catalogue, "structure": structure, "TIERS": TIERS, "page_header": page_header})
elif S["page"] == "About":
    page_about()
elif S["page"] == "Build":
    page_build()
else:
    page_home()
