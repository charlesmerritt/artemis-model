"""Step 7 — the open-menu deck's slides, rebuilt on the LETO-stand plan over the v4 rasters.

2026-10-08's `deck/build.py`, pointed at this experiment's outputs. The deck's plan becomes the
LETO-stand plan. Its "before" column becomes the deck's own published-pixel plan (2026-10-12
`outputs/published/summary.json`, the deck rebuilt), the raster-set table gains this run as its
last row, and a new `stands` slide shows the units. Images are uploaded to the artifact first;
`deck_assets.json` maps each PNG's name to its `/_blob/` id. Writes `deck/project/slides/*.html`
and `deck/project/deck.json`.

    uv run python experiments/2026-10-19_fl5-leto-stands/07_deck.py
"""
from __future__ import annotations

import json
import sys

import pandas as pd

import common as C

sys.path.insert(0, str(C.PERMISSIVE / "deck"))
from charts import (AXIS, BAR, BG, CLEARCUT, GRID, INK, KICK, MUTED, PARTIAL, SANS, SERIF,  # noqa: E402
                    TARGET, TARGET_TXT, YEARS, bar_chart, dev_color, footer, header, p)

D = C.OUTPUTS / C.SET_NAME
PRIOR = C.RASTER_SETS / "outputs"
ROOT = C.EXP / "deck"
SL = ROOT / "project/slides"
SL.mkdir(parents=True, exist_ok=True)

DARK = "#1f2a24"
ALT = "#ebe7dc"
YOUNG = "#f2a33a"
RIP = "#2b5c8a"
summary = json.loads((D / "summary.json").read_text())
frames = json.loads((D / "frames.json").read_text())["cycles"]
land = pd.read_csv(D / "landscape_by_cycle.csv")
viol = pd.read_csv(D / "deviation_by_cycle.csv")
plan = pd.read_csv(D / "plan.csv.gz")
events = pd.read_csv(D / "events.csv.gz")
cap = pd.read_csv(D / "capacity.csv").set_index("key")
st = json.loads((C.OUTPUTS / "stands_summary.json").read_text())
fvs_info = json.loads((C.WORK / "fvs_inputs.json").read_text())
lib_size = pd.read_csv(C.OUTPUTS / "library_size.csv").set_index("raster_set").loc[C.SET_NAME]
fig_info = json.loads((D / "fig_stands_suwannee.json").read_text())
comparison = pd.read_csv(PRIOR / "comparison.csv").set_index("raster_set")
fia = pd.read_csv(PRIOR / "suwannee.csv").iloc[0]
pub = json.loads((PRIOR / "published/summary.json").read_text())
pub_cap = pd.read_csv(PRIOR / "published/capacity.csv").set_index("key")
v4px = comparison.loc["gate-v4"]
BASE = {"evenflow_cost": pub["evenflow_cost"], "owner": pub["owner_mean_abs_dev_pct"],
        "county": pub["county_mean_abs_dev_pct"], "landscape": pub["landscape_mean_dev_pct"]}
ASSETS = json.loads((C.EXP / "deck_assets.json").read_text())
BLOBS = {2022 + 5 * k: ASSETS[f"cut_{2022 + 5 * k}.png"] for k in range(11)}
NAME = {"Suwanee": "Suwannee"}
STANDS = int(summary["stands"])
ACRES = float(summary["acres"])
suw = cap.loc["Suwanee"]
op = cap.loc["Other public"]
tgt = summary["target_cuft_per_cycle"]
cd = viol[viol["dimension"] == "county"].groupby("key")["deviation_pct"].mean()
og = viol[viol["dimension"] == "owner_group"].groupby("key")["deviation_pct"].mean()
worst = viol.loc[viol["deviation_pct"].abs().idxmax()]
fails = int(pd.read_csv(C.WORK / "fvs_failures.csv")["run_hash"].nunique())

PRESC = {
    "pine_plantation_short_rotation": "Pine plantation, short rotation",
    "pine_plantation_long_rotation": "Pine plantation, long rotation",
    "natural_short_rotation": "Natural-regen short rotation",
    "hardwood_clearcut_regen": "Hardwood clearcut and regen",
    "family_light_thin": "Light thin",
    "family_uneven_aged_selection": "Uneven-aged selection",
    "public_selection_light": "Light selection",
    "public_thin_restore": "Thin and restore",
    "no_management": "Grow only",
}
FOOT = (f"FL5 v4: {STANDS:,} LETO stands, {ACRES / 1000:,.0f}k ac · TPO target: 2013–2024 reports · "
        f"plan: best of {summary['restarts']} annealing searches")
written = []


def section(sid, body, bg=BG, notes=""):
    html = (f'<section id="{sid}" data-transition="fade" style="background:{bg}; color:{INK}; '
            f'font-family:{SANS}">\n' + "\n".join(body) + f"\n<aside>{notes}</aside>\n</section>\n")
    if len(notes) > 4000:
        raise ValueError(f"{sid}: speaker notes over 4,000 characters")
    (SL / f"{sid}.html").write_text(html)
    written.append(sid)


def pct(v, digits=0):
    return f"{v:+.{digits}f}%".replace("-", "−")


def k(v):
    return f"{v / 1000:,.0f}k"


# ---------------------------------------------------------------- cover
section("cover", [
    f'<div style="position:absolute; left:128px; top:128px; width:1664px; display:flex; flex-direction:column; gap:24px">'
    f'<p style="font-size:24px; font-weight:600; letter-spacing:2px; color:#9cc47a">ARTEMIS · FL5 HARVEST SCHEDULING</p>'
    f'<h1 style="font-family:{SERIF}; font-size:120px; font-weight:600; line-height:1.05; color:#f6f4ee">Every owner,<br>every regime, real stands</h1>'
    f'<p style="font-size:40px; line-height:1.3; color:#c9d3c4; width:1400px">The open-menu schedule rerun on {STANDS:,} LETO stands over the v4 repaired TreeMap and ownership, with added-back forest at its dated age.</p></div>',
    '<div style="position:absolute; left:128px; top:690px; width:1664px; display:flex; flex-direction:row; gap:64px">'
    + "".join(
        f'<div style="flex:1; display:flex; flex-direction:column; gap:8px; padding:0 0 0 32px; border-left:2px solid #4f8a4a">'
        f'<p style="font-family:{SERIF}; font-size:72px; font-weight:600; line-height:1; color:#f6f4ee">{a}</p>'
        f'<p style="font-size:24px; line-height:1.35; color:#c9d3c4">{b}</p></div>'
        for a, b in [(pct(summary["landscape_mean_dev_pct"], 1), f"mean five-county miss against TPO, from {pct(BASE['landscape'], 1)} on published pixels"),
                     (f'{suw["plan_pct_of_target"]:.0f}%', f"of Suwannee's 50-year TPO total delivered, from {pub_cap.loc['Suwanee', 'plan_pct_of_target']:.0f}%"),
                     (f"{STANDS / 1000:,.0f}k", "LETO stands scheduled, each one contiguous piece of ground")])
    + "</div>",
    '<p style="position:absolute; left:128px; bottom:64px; width:1664px; font-size:24px; color:#9aa39b">Five-county north Florida pilot: Baker, Columbia, Hamilton, Suwannee, Union · run 2026-10-19</p>',
], bg=DARK, notes=(
    "This deck asks the open-menu question again, on better ground. Every owner class may still take every cutting prescription; forest type still filters. "
    "What changed is the landscape under the schedule. The October 12 deck scheduled pixel classes of the published TreeMap: every pixel sharing a TreeMap plot, a county and an owner class was one stand, up to 17 thousand acres, scattered across a county. "
    f"Here the stands are LETO management units, {STANDS:,} of them: contiguous pieces of forest from LETO's cellular automata, split at riparian buffers and county lines. "
    "They sit on the v4 repaired rasters, where the TreeMap and the ownership raster were repaired together, and every added-back acre carries a dated stand age and a real young FIA plot rather than a mature donor's trees. "
    f"Headline: the five-county harvest averages {pct(summary['landscape_mean_dev_pct'], 1)} against TPO, against {pct(BASE['landscape'], 1)} on published pixels, "
    f"and Suwannee, the county the last deck could not supply, delivers {suw['plan_pct_of_target']:.0f}% of its 50-year TPO total instead of {pub_cap.loc['Suwanee', 'plan_pct_of_target']:.0f}%."))

# ---------------------------------------------------------------- the menu (unchanged content)
owners = ["Family", "Corporate", "Federal", "State", "Local"]
cols = [("Light thin", "any"), ("Thin and restore", "any"), ("Uneven-aged selection", "any"), ("Light selection", "any"),
        ("Pine short rotation", "pine"), ("Pine long rotation", "pine"), ("Natural-regen rotation", "any"), ("Hardwood clearcut", "hardwood, other")]
before = {"Family": {0, 2, 5}, "Corporate": {4, 5, 7}, "Federal": {3, 1}, "State": {3, 1, 5}, "Local": {3, 1}}
x0, w0, cw, top, rh = 128, 260, 175, 330, 76
body = [header("THE OPEN MENU", "Every owner class may take every regime")]
for j, (c, ft) in enumerate(cols):
    body.append(p(c, x0 + w0 + j * cw, top - 92, cw - 12, 24, INK, "center", 600))
    body.append(p(ft, x0 + w0 + j * cw, top + 5 * rh + 14, cw - 12, 24, MUTED, "center"))
for i, o in enumerate(owners):
    y = top + i * rh
    body.append(f'<div style="position:absolute; left:{x0}px; top:{y}px; width:{w0 + 8 * cw}px; height:{rh}px; '
                f'background:{"#ebe7dc" if i % 2 == 0 else BG}"></div>')
    body.append(p(o, x0 + 16, y + 20, w0 - 16, 24, INK, "left", 600))
    for j in range(8):
        fill = BAR if j in before[o] else "#9cc47a"
        body.append(f'<div style="position:absolute; left:{x0 + w0 + j * cw + (cw - 12) / 2 - 16:.0f}px; top:{y + 22}px; '
                    f'width:32px; height:32px; border-radius:50%; background:{fill}"></div>')
body.append(p("forest type →", x0 + 16, top + 5 * rh + 14, w0 - 16, 24, MUTED, "left"))
legend_y = top + 5 * rh + 80
body.append(f'<div style="position:absolute; left:{x0}px; top:{legend_y}px; width:1664px; display:flex; flex-direction:row; gap:48px; align-items:center">'
            f'<div style="width:28px; height:28px; border-radius:50%; background:{BAR}"></div><p style="font-size:24px; color:{INK}">on the owner-specific menu</p>'
            f'<div style="width:28px; height:28px; border-radius:50%; background:#9cc47a"></div><p style="font-size:24px; color:{INK}">newly open to this owner</p>'
            f'<p style="font-size:24px; color:{MUTED}">Grow only stays on every menu; riparian stays grow only.</p></div>')
body.append(footer("config/management_regimes.yaml · forest type still filters: no pine plantation on a hardwood stand"))
section("menu", body, notes=(
    "The menu is the October deck's, unchanged. Rows are owner classes, columns are the eight cutting prescriptions. Dark dots are what each class could do under owner-specific menus; light dots are what the open menu adds. Every class has all eight. "
    "Forest type is the one thing still held fixed, along the bottom: the two pine plantation rotations only go on pine stands, the hardwood clearcut only on hardwood or mixed stands, the rest on anything. "
    "Short rotations repeat inside the 50 years, replanted each time, and every regime can start 0 to 25 years late in five-year steps. Riparian units are grow only, never cut. "
    "What is new in this deck is not the menu but the stands it is applied to, next."))

# ---------------------------------------------------------------- stands (new)
body = [header("THE STANDS", f"{STANDS:,} LETO stands replace {int(comparison.loc['gate-v4', 'stands']):,} pixel classes")]
body.append(f'<img src="/_blob/{ASSETS["fig_stands_suwannee.png"]}" alt="A 6 km square of Suwannee: pixel classes on the left, LETO management units on the right with added-back young stands and riparian units filled" '
            f'style="position:absolute; left:96px; top:270px; width:1260px; height:635px; object-fit:contain">')
cards = [(f"{st['parent_stands']:,}", "parent stands from LETO's cellular automata on the v4 TreeMap, with repaired ownership as a hard edge"),
         (f"{st['riparian_stands']:,}", f"riparian units, {st['riparian_acres'] / 1000:,.0f}k ac, split off by NHD buffers: grow only"),
         (f"{st['young_plot_acres'] / 1000:,.0f}k ac", f"in {st['young_plot_stands']:,} stands led by added-back forest: a young FIA plot at its dated age (0–20)")]
body.append('<div style="position:absolute; left:1400px; top:270px; width:392px; display:flex; flex-direction:column; gap:28px">' + "".join(
    f'<div style="display:flex; flex-direction:column; gap:6px; padding:0 0 0 24px; border-left:4px solid {col}">'
    f'<p style="font-family:{SERIF}; font-size:56px; font-weight:600; line-height:1; color:{INK}">{a}</p>'
    f'<p style="font-size:24px; line-height:1.35; color:{MUTED}">{b}</p></div>'
    for (a, b), col in zip(cards, (BAR, RIP, YOUNG))) + "</div>")
body.append(footer("LETO v1 CA (Maine baseline) · NHD riparian split, Florida first-pass rules · #88 young plots · each stand's FVS run: its parent's largest donor"))
section("stands", body, notes=(
    f"What the schedule now treats as a stand. The square is 6 kilometres of Suwannee. On the left, each colour is one pixel class from the October 12 run: {fig_info['pixel_classes_in_view']} of them in view, and each one continues across the whole county, so a single decision painted scattered pixels everywhere. "
    f"On the right, the same ground as LETO management units: {fig_info['units_in_view']} in view, each a contiguous piece. Blue are riparian units, which are never cut; orange are units led by added-back forest. "
    f"Across the five counties LETO's cellular automata draws {st['parent_stands']:,} parent stands on the v4 TreeMap, using the repaired ownership raster as a hard edge, with the LETO v1 Maine settings. "
    f"NHD stream and waterbody buffers split off {st['riparian_stands']:,} riparian units, {st['riparian_acres'] / 1000:,.0f} thousand acres, and every unit is split at county lines so it counts against one county's TPO target. "
    f"That leaves {STANDS:,} scheduled stands on {ACRES / 1000:,.0f} thousand acres, the same acreage as the v4 pixel run to within a few hundred acres. "
    "The added-back forest is new too. Each added-back pixel now has its own TreeMap ID with a stand age dated from its cut year, by Obata and Hansen, and a real young FIA plot of its neighbour's forest type at that age. "
    "Caveats. A stand's FVS run is its parent's largest donor plot, LETO's representative plot, so mixed parents are simplified. "
    f"{100 * st['parent_stands_under_5_ac'] / st['parent_stands']:.0f}% of parent stands are under 5 acres, mostly one- and two-cell fragments with no same-owner neighbour; LETO keeps them, and the minimum harvestable area is not enforced, so they inflate the stand count far more than the acreage. {st['dropped']['acres_on_masked_owners'] / 1000:,.0f} thousand acres of unknown owner are left out, as in the pixel runs."))

# ---------------------------------------------------------------- library
body = [header("THE TRAJECTORY LIBRARY", "One FVS run per plot, regime and offset, shared by every stand")]
cards = [(f"{lib_size['options_per_stand']:.1f}", f"options per stand on average, against {pub['options_per_stand']:.1f} on pixel classes"),
         (f"{int(lib_size['distinct_runs']) / 1000:,.1f}k", "distinct FVS runs, one per plot × regime × offset"),
         (f"{fvs_info['plot_stands'] + fvs_info['young_stands']:,}", f"FVS stands: {fvs_info['plot_stands']} FIA plots and {fvs_info['young_stands']:,} young plots at dated ages"),
         ("0–25 yr", "timing offsets in five-year steps; short rotations repeat inside 50 years")]
body.append('<div style="position:absolute; left:128px; top:330px; width:1664px; display:grid; grid-template-columns:repeat(2, 1fr); gap:40px">' + "".join(
    f'<div style="display:flex; flex-direction:column; gap:12px; padding:40px; background:#ebe7dc; border-radius:16px">'
    f'<p style="font-family:{SERIF}; font-size:72px; font-weight:600; line-height:1; color:{INK}">{a}</p>'
    f'<p style="font-size:32px; line-height:1.3; color:{MUTED}">{b}</p></div>' for a, b in cards) + "</div>")
body.append(footer(f"FVSsn (open-main 1cdc1412, NVEL 4fa39a0), reproducing the deck's cached runs exactly; {fails} of {int(lib_size['distinct_runs']):,} runs failed and are dropped"))
section("library", body, notes=(
    f"Moving from about 13 thousand pixel classes to {STANDS:,} stands does not multiply FVS work, because runs are shared: every stand whose representative plot is the same runs each regime once. "
    f"The library is {int(lib_size['options']):,} stand options over {int(lib_size['distinct_runs']):,} distinct FVS runs. "
    f"The FVS stands are {fvs_info['plot_stands']} FIA plots and {fvs_info['young_stands']:,} young plots. A young plot stand is the young FIA plot's trees, per acre, at the pixel's dated age, on the neighbour plot's site record. "
    f"Options per stand average {lib_size['options_per_stand']:.1f}, against {pub['options_per_stand']:.1f} on pixel classes. "
    f"FVS is the deck's build, and it reproduces the deck's cached runs to the cubic foot, so the deck's 18 thousand runs were reused. {fails} runs of the new batch, and the deck's one known failure, stopped on a floating-point trap; those options are dropped and every stand keeps a full menu."))

# ---------------------------------------------------------------- schedule
planned = land["volume_cuft"].tolist()
pub_land = pd.read_csv(PRIOR / "published/deviation_by_cycle.csv")
pub_planned = (pub_land[pub_land["dimension"] == "county"].groupby("cycle")["volume_cuft"].sum()).tolist()
miss = (tgt * 10 - sum(planned)) / 10
body = [header("SIMULATED ANNEALING HARVEST SCHEDULE",
               f"Within {max(abs(d) for d in land['deviation_pct']):.0f}% of TPO in every period")]
body.append(p("M ft³ per 5-year period", 128, 262, 400))
body += bar_chart(planned, tgt, 248, 300, 1544, 560, 450e6, [0, 100e6, 200e6, 300e6, 400e6],
                  target_label=f"TPO target {tgt / 1e6:.1f} M ft³")
body.append(f'<div style="position:absolute; top:110px; left:1292px; width:500px; display:flex; flex-direction:column; gap:4px; '
            f'padding:16px 0 16px 24px; background:{BG}; border-left:4px solid {BAR}">'
            f'<p style="font-family:{SERIF}; font-size:72px; font-weight:600; line-height:1; color:{INK}">{"−" if miss > 0 else "+"}{abs(miss) / 1e6:.0f} M ft³</p>'
            f'<p style="font-size:24px; line-height:1.35; color:{INK}">per period on average ({pct(summary["landscape_mean_dev_pct"], 1)}), against {pct(BASE["landscape"], 1)} on published pixels</p></div>')
body.append(footer(FOOT))
section("schedule", body, notes=(
    f"The schedule annealing chose on the LETO stands, as bars under the TPO line. Planned removals run from {min(planned) / 1e6:.0f} to {max(planned) / 1e6:.0f} million cubic feet per five-year period against a target of {tgt / 1e6:.1f}. "
    f"Over 50 years that is {sum(planned) / 1e9:.2f} billion cubic feet against {tgt * 10 / 1e9:.2f} billion. The published-pixel plan in the October deck averaged {pct(BASE['landscape'], 1)} and delivered {sum(pub_planned) / 1e9:.2f} billion. "
    f"Search: {summary['restarts']} independent annealing runs at cooling factor 0.98 from a greedy seed, the deck's search with half its restarts, because each restart now covers {STANDS:,} stands instead of 11,831. "
    f"The best objective is {summary['objective_best']:.3f}; the worst restart is {summary['objective_worst_seed']:.3f}."))


# ---------------------------------------------------------------- small multiples


def multiples(sid, kicker, title, dim, keys, ncol, notes, ymax_round=50e6):
    body = [header(kicker, title)]
    v = viol[viol["dimension"] == dim]
    gapx = 72
    pw = (1664 - 120 - gapx * (ncol - 1)) / ncol
    nrow = -(-len(keys) // ncol)
    ph = 210 if nrow > 1 else 400
    for i, key in enumerate(keys):
        r, c = divmod(i, ncol)
        left = 128 + 120 + c * (pw + gapx)
        top = 360 + r * (ph + 150)
        s = v[v["key"] == key].sort_values("cycle")
        vals, tg = s["volume_cuft"].tolist(), s["target_cuft"].tolist()
        ym = max(max(vals), max(tg)) * 1.18
        step = ymax_round
        while ym / step > 4:
            step *= 2
        while ym / step < 2:
            step /= 2
        ticks = [0] + [step * t for t in range(1, int(ym // step) + 1)]
        ym = ticks[-1] * 1.15
        body.append(p(f'<b>{NAME.get(key, key)}</b> · target {tg[0] / 1e6:.0f} M ft³ · mean {pct(s["deviation_pct"].mean())}',
                      left - 120, top - 64, pw + 120, 24, INK))
        body += bar_chart(vals, tg, left, top, pw, ph, ym, ticks, label_dev=False,
                          year_every=3 if pw < 600 else 1)
    body.append(footer(FOOT))
    section(sid, body, notes=notes)


pub_viol = pd.read_csv(PRIOR / "published/deviation_by_cycle.csv")
pub_og = pub_viol[pub_viol["dimension"] == "owner_group"].groupby("key")["deviation_pct"].mean()
pub_cd = pub_viol[pub_viol["dimension"] == "county"].groupby("key")["deviation_pct"].mean()
multiples("owners", "BY OWNER GROUP",
          "Every owner group within " + f"{max(abs(og[g]) for g in og.index):.0f}% of target on average",
          "owner_group", ["Private", "Federal (NF)", "Other public"], 3, notes=(
              "The annealer scores each TPO owner group separately. Bars are planned removals per period, the orange line is that group's TPO target. "
              f"Private, which carries 92% of the target, averages {pct(og['Private'], 1)} (published pixels: {pct(pub_og['Private'], 1)}). "
              f"Federal averages {pct(og['Federal (NF)'], 1)}. Other public, state and local land, averages {pct(og['Other public'], 1)} (published pixels: {pct(pub_og['Other public'], 1)}): "
              f"the repaired ownership raster gives it more forest, and its 50-year ceiling is now {op['max_pct_of_target']:.0f}% of target against {pub_cap.loc['Other public', 'max_pct_of_target']:.0f}%."))
multiples("counties", "BY COUNTY",
          f"Suwannee: {pct(cd['Suwanee'])} on LETO stands, from {pct(pub_cd['Suwanee'])} on published pixels",
          "county", ["Baker", "Columbia", "Hamilton", "Suwanee", "Union"], 3, notes=(
              "The same plan by county. "
              + " ".join(f"{NAME.get(c, c)} averages {pct(cd[c], 1)}." for c in ["Baker", "Columbia", "Hamilton", "Union"])
              + f" Suwannee averages {pct(cd['Suwanee'], 1)}, against {pct(pub_cd['Suwanee'], 1)} in the October deck. "
              f"Suwannee has the largest TPO target of the five, {viol[(viol['key'] == 'Suwanee')]['target_cuft'].iloc[0] / 1e6:.0f} million cubic feet a period. "
              f"On the repaired rasters it starts with {suw['acres'] / 1000:,.0f} thousand acres in the plan and {suw['start_merch_cuft'] / 1e6:,.0f} million cubic feet of merchantable volume, against {comparison.loc['published', 'suwannee_acres'] / 1000:,.0f} thousand acres and {comparison.loc['published', 'suwannee_start_merch_cuft'] / 1e6:,.0f} million on published pixels. "
              "The next slides put this in error terms, then ask whether it is supportable."), ymax_round=25e6)

# ---------------------------------------------------------------- total error
body = [header("TOTAL ERROR", f"Even-flow error {BASE['evenflow_cost']:.2f} → {summary['evenflow_cost']:.2f}")]
rows = [("Even-flow cost", "Σ squared relative miss, 80 targets", f"{BASE['evenflow_cost']:.2f}", f"{summary['evenflow_cost']:.2f}"),
        ("Owner group miss", "mean |%| per group and period", f"{BASE['owner']:.1f}%", f"{summary['owner_mean_abs_dev_pct']:.1f}%"),
        ("County miss", "mean |%| per county and period", f"{BASE['county']:.1f}%", f"{summary['county_mean_abs_dev_pct']:.1f}%"),
        ("Five-county total", "mean signed miss per period", pct(BASE['landscape'], 1), pct(summary['landscape_mean_dev_pct'], 1)),
        ("Worst single cell", "largest |%| of the 80", f"{pub['worst_cell_abs_dev_pct']:.0f}%", f"{summary['worst_cell_abs_dev_pct']:.0f}%")]
body.append(f'<div style="position:absolute; left:128px; top:300px; width:1664px; display:flex; flex-direction:column">'
            f'<div style="display:flex; flex-direction:row; padding:0 0 12px 0; border-bottom:2px solid {AXIS}">'
            f'<p style="width:820px; font-size:24px; font-weight:600; color:{MUTED}">Measure</p>'
            f'<p style="width:420px; font-size:24px; font-weight:600; text-align:right; color:{MUTED}">Published pixels (Oct 12)</p>'
            f'<p style="width:424px; font-size:24px; font-weight:600; text-align:right; color:{KICK}">v4 LETO stands</p></div>'
            + "".join(
                f'<div style="display:flex; flex-direction:row; align-items:center; padding:18px 0; border-bottom:1px solid {GRID}">'
                f'<div style="width:820px; display:flex; flex-direction:column; gap:2px"><p style="font-size:32px; font-weight:600; color:{INK}">{a}</p>'
                f'<p style="font-size:24px; color:{MUTED}">{b}</p></div>'
                f'<p style="width:420px; font-family:{SERIF}; font-size:48px; text-align:right; color:{MUTED}">{c}</p>'
                f'<p style="width:424px; font-family:{SERIF}; font-size:48px; font-weight:600; text-align:right; color:{INK}">{d}</p></div>'
                for a, b, c, d in rows) + "</div>")
body.append(footer("Same open menu, TPO targets, objective weights and annealer in both columns; the landscape differs · 2026-10-12 published row and this run"))
section("error", body, notes=(
    "Total error, three ways, against the October deck's own plan on published pixels. Both columns use the same open menu, TPO targets, objective and annealer; what differs is the ground: published TreeMap pixel classes on the left, LETO stands on the v4 repaired rasters on the right. "
    f"The even-flow cost the annealer minimises goes from {BASE['evenflow_cost']:.2f} to {summary['evenflow_cost']:.2f}. "
    f"The average owner group misses its target by {summary['owner_mean_abs_dev_pct']:.1f}% in a period, against {BASE['owner']:.1f}%, and the average county by {summary['county_mean_abs_dev_pct']:.1f}%, against {BASE['county']:.1f}%. "
    f"The worst single cell is {NAME.get(worst['key'], worst['key'])} in {2022 + 5 * int(worst['cycle'])} at {pct(worst['deviation_pct'])}. "
    f"For reference, the v4 raster on pixel classes reached an even-flow cost of {v4px['evenflow_cost']:.2f} and a five-county mean of {pct(v4px['landscape_mean_dev_pct'], 1)}; the stands slide explains what the LETO units change."))

# ---------------------------------------------------------------- error grid
keys = [("county", key) for key in ["Baker", "Columbia", "Hamilton", "Suwanee", "Union"]] + \
       [("owner_group", key) for key in ["Private", "Federal (NF)", "Other public"]]
body = [header("ERROR BY TARGET AND PERIOD", "Where the remaining error sits")]
gx, gy, lw, cwid, rhh = 128, 300, 300, 136, 64
for j, yr in enumerate(YEARS):
    body.append(p(str(yr), gx + lw + j * cwid, gy, cwid, 24, MUTED, "center", 600))
for i, (dim, key) in enumerate(keys):
    y = gy + 48 + i * rhh + (24 if dim == "owner_group" else 0)
    body.append(p(NAME.get(key, key), gx, y + 16, lw - 16, 24, INK, "left", 600))
    s = viol[(viol["dimension"] == dim) & (viol["key"] == key)].sort_values("cycle")
    for j, d in enumerate(s["deviation_pct"]):
        fill, txt = dev_color(d)
        body.append(f'<p style="position:absolute; left:{gx + lw + j * cwid}px; top:{y}px; width:{cwid - 4}px; height:{rhh - 4}px; '
                    f'background:{fill}; font-size:24px; line-height:{(rhh - 4) / 24:.2f}; text-align:center; color:{txt}">{pct(d)}</p>')
body.append(p("COUNTIES", gx, gy + 4, lw, 24, KICK, "left", 600, "; letter-spacing:2px"))
body.append(p("OWNER GROUPS", gx, gy + 48 + 5 * rhh + 2, lw, 24, KICK, "left", 600, "; letter-spacing:2px"))
body.append(p("Blue: under target · orange: over · paler is closer", gx + lw, gy + 48 + 8 * rhh + 48, 1200, 24, MUTED))
body.append(footer(FOOT))
grid_rows = viol.assign(a=viol["deviation_pct"].abs()).groupby(["dimension", "key"])["a"].max().sort_values(ascending=False)
section("error-grid", body, notes=(
    "Every one of the 80 targets the annealer scores: rows are the five counties and three owner groups, columns the ten periods, each cell the planned harvest's percentage miss. Blue is under target, orange over, fading to the background near zero. "
    "The largest misses by row: " + "; ".join(f"{NAME.get(key, key)} up to {v:.0f}%" for (dim, key), v in grid_rows.head(3).items()) + ". "
    "In the October deck two rows held nearly all the error, Suwannee at −36% to −37% through 2047 and Other public at −16% to −19%."))

# ---------------------------------------------------------------- capacity
body = [header("SUPPLY", f"Suwannee's ceiling: {pub_cap.loc['Suwanee', 'max_pct_of_target']:.0f}% → {suw['max_pct_of_target']:.0f}% of its TPO total")]
order = ["Suwanee", "Other public", "Private", "Hamilton", "Columbia", "Union", "Baker", "Federal (NF)"]
bx, bw, by, bh = 128 + 330, 1100, 320, 62
xmax = 300
svg = [f'<svg xmlns="http://www.w3.org/2000/svg" aria-label="Most each target could supply over 50 years, as % of ten periods of target, published pixels and LETO stands" '
       f'viewBox="0 0 {bw} {bh * len(order)}" style="position:absolute; left:{bx}px; top:{by}px; width:{bw}px; height:{bh * len(order)}px">']
for i, key in enumerate(order):
    before_v, after_v = pub_cap.loc[key, "max_pct_of_target"], cap.loc[key, "max_pct_of_target"]
    svg.append(f'<rect x="0" y="{i * bh + 10}" width="{min(before_v, xmax) / xmax * bw:.1f}" height="{(bh - 24) / 2:.1f}" rx="3" fill="#c5d3bd"/>')
    svg.append(f'<rect x="0" y="{i * bh + 10 + (bh - 24) / 2 + 2:.1f}" width="{min(after_v, xmax) / xmax * bw:.1f}" height="{(bh - 24) / 2:.1f}" rx="3" fill="{BAR}"/>')
svg.append(f'<line x1="{100 / xmax * bw:.1f}" y1="0" x2="{100 / xmax * bw:.1f}" y2="{bh * len(order)}" stroke="{TARGET}" stroke-width="4"/></svg>')
body.append("".join(svg))
for i, key in enumerate(order):
    body.append(p(NAME.get(key, key), 128, by + i * bh + 14, 310, 24, INK, "right", 600))
    v = cap.loc[key, "max_pct_of_target"]
    body.append(p(f"{v:.0f}%" + ("+" if v > xmax else ""), bx + min(v, xmax) / xmax * bw + 12 if v <= xmax - 30 else bx + bw - 130,
                  by + i * bh + 22, 120, 24, INK if v <= xmax - 30 else BG, "left", 600))
body.append(f'<div style="position:absolute; left:{bx}px; top:{by + bh * len(order) + 12}px; width:1100px; display:flex; flex-direction:row; gap:32px; align-items:center">'
            f'<div style="width:28px; height:16px; background:#c5d3bd"></div><p style="font-size:24px; color:{INK}">published pixels</p>'
            f'<div style="width:28px; height:16px; background:{BAR}"></div><p style="font-size:24px; color:{INK}">v4 LETO stands</p>'
            f'<p style="font-size:24px; font-weight:600; color:{TARGET_TXT}">line: ten periods of TPO target</p></div>')
body.append(f'<div style="position:absolute; left:1300px; top:330px; width:492px; display:flex; flex-direction:column; gap:16px; padding:24px 0 24px 32px; background:{BG}; border-left:4px solid {BAR}">'
            f'<p style="font-family:{SERIF}; font-size:48px; font-weight:600; line-height:1.1; color:{INK}">Suwannee plans {suw["plan_pct_of_target"]:.0f}%</p>'
            f'<p style="font-size:24px; line-height:1.4; color:{INK}">of its 50-year TPO total, against {pub_cap.loc["Suwanee", "plan_pct_of_target"]:.0f}% before. Its ceiling, every stand on its highest-volume option, is {suw["max_pct_of_target"]:.0f}%.</p></div>')
body.append(footer("Upper bound: every stand takes its largest 50-year removal, independently · capacity.csv"))
section("capacity", body, notes=(
    "Is the remaining miss the search, or the forest? For each target, put every stand on whichever option removes the most over 50 years, ignoring even flow. If that cannot reach ten periods of target, no schedule can. Pale bars are the October deck on published pixels, dark bars this run. "
    f"Suwannee's ceiling goes from {pub_cap.loc['Suwanee', 'max_pct_of_target']:.0f}% to {suw['max_pct_of_target']:.0f}% of its 50-year TPO total, and the plan delivers {suw['plan_pct_of_target']:.0f}%, against {pub_cap.loc['Suwanee', 'plan_pct_of_target']:.0f}%. "
    f"Other public goes from {pub_cap.loc['Other public', 'max_pct_of_target']:.0f}% to {op['max_pct_of_target']:.0f}%. "
    f"Where the supply came from. The repaired ownership raster restores forest Harris had left unowned or non-forest, and the v4 add-back restores harvested and regrowing forest TreeMap had dropped. On the v4 pixel classes the Suwannee ceiling was {v4px['suwannee_max_pct_of_tpo']:.0f}% and the plan {v4px['suwannee_plan_pct_of_tpo']:.0f}%. "
    f"The caveat from the last deck stands: TPO's Suwannee target is about 1.8 times the net growth FIA measures there, so meeting it relies on FVS regrowing managed stands faster than FIA sees the county's forest grow today."))

# ---------------------------------------------------------------- raster sets (one row added)
body = [header("THE REPAIRED RASTERS", "Repaired rasters find Suwannee's forest; LETO stands schedule it")]
rows = [("published", "Published TreeMap", "—"), ("ownership-only", "Published + owner repair", "—"),
        ("gated", "v1 gated", None), ("gate-v2", "v2", None), ("gate-v3", "v3", None), ("gate-v4", "v4", None)]
th = ("padding:12px 16px; font-weight:600; text-align:right; color:#6b706a")
table = [f'<table style="position:absolute; top:268px; left:128px; width:1664px; font-family:{SANS}; font-size:28px; color:{INK}">',
         f'<tr><th style="padding:12px 16px; font-weight:600; width:25%; color:#6b706a">Landscape</th><th style="{th}; width:10%">Forest acres</th>'
         f'<th style="{th}; width:12%">Young added</th><th style="{th}; width:16%">Suwannee forest (% of FIA)</th><th style="{th}; width:12%">5-county vs TPO</th>'
         f'<th style="{th}; width:11%">Even-flow cost</th><th style="{th}; width:14%">Suwannee vs TPO: plan / most</th></tr>']


def trow(label, forest, young, suw_ac, land_dev, cost, plan_pct, max_pct, shade=False, bold=False):
    td = "padding:10px 16px; text-align:right"
    w = "font-weight:600; " if bold else ""
    good = "#2b5c8a"
    return (f'<tr style="background:{"#ebe7dc" if shade else BG}"><td style="padding:10px 16px; {w}color:{INK}">{label}</td>'
            f'<td style="{td}; {w}color:{INK}">{forest / 1000:,.0f}k</td><td style="{td}; {w}color:{INK}">{young}</td>'
            f'<td style="{td}; {w}color:{INK}">{suw_ac / 1000:,.0f}k ({100 * suw_ac / fia["fia_forest_acres"]:.0f}%)</td>'
            f'<td style="{td}; {w}color:{good if abs(land_dev) < 5 else INK}">{pct(land_dev, 1)}</td>'
            f'<td style="{td}; {w}color:{good if cost < 0.5 else INK}">{cost:.2f}</td>'
            f'<td style="{td}; {w}color:{TARGET_TXT}">{plan_pct:.0f}% / {max_pct:.0f}%</td></tr>')


for i, (rs, label, young) in enumerate(rows):
    r = comparison.loc[rs]
    table.append(trow(label, r["forest_acres"], young or f"{r['added_back_young_acres'] / 1000:,.0f}k", r["suwannee_acres"],
                      r["landscape_mean_dev_pct"], r["evenflow_cost"], r["suwannee_plan_pct_of_tpo"], r["suwannee_max_pct_of_tpo"],
                      shade=(i == 0)))
table.append(trow("v4, LETO stands", ACRES, f"{st['add_back_acres_cells'] / 1000:,.0f}k*", suw["acres"],
                  summary["landscape_mean_dev_pct"], summary["evenflow_cost"], suw["plan_pct_of_target"], suw["max_pct_of_target"],
                  bold=True))
table.append("</table>")
body.append("".join(table))
body.append(f'<p style="position:absolute; top:900px; left:128px; width:1664px; font-size:24px; color:{MUTED}">* dated stand age and a real young FIA plot (#88), not the age-5 scaled donor list the pixel rows use</p>')
body.append(footer("Pixel rows: 2026-10-12, best of 22 searches · LETO row: this run, best of " + f"{summary['restarts']} · FIA EVALIDator 2022"))
section("raster-sets", body, notes=(
    "Which rasters, and which stands. The first six rows are the October 12 rerun of this deck's plan on each repaired raster set, all on pixel classes: the published TreeMap; the published TreeMap with only the ownership repaired; and the four add-back gates v1 to v4. "
    "Repaired ownership alone adds about 153 thousand acres of existing forest; the gates add back 78 to 185 thousand acres of young forest. "
    f"The last row is this deck: the v4 rasters, conservative gate, scheduled on LETO stands, with the added-back forest at its dated age on a real young FIA plot. "
    f"It meets the five-county target at {pct(summary['landscape_mean_dev_pct'], 1)} with an even-flow cost of {summary['evenflow_cost']:.2f}, and Suwannee delivers {suw['plan_pct_of_target']:.0f}% of its TPO total with a ceiling of {suw['max_pct_of_target']:.0f}%, "
    f"against {v4px['suwannee_plan_pct_of_tpo']:.0f}% and {v4px['suwannee_max_pct_of_tpo']:.0f}% for the same raster on pixel classes. "
    f"FIA's 2022 estimate for Suwannee is {fia['fia_forest_acres'] / 1000:,.0f} thousand acres of forest, {fia['fia_growing_stock_cuft'] / 1e6:,.0f} million cubic feet of growing stock and {fia['fia_net_growth_cuft_per_yr'] / 1e6:.1f} million a year of net growth; the TPO target is {fia['tpo_2013_2024_cuft_per_yr'] / 1e6:.1f} million a year."))

# ---------------------------------------------------------------- what owners chose
groups = [("Short rotation", ["pine_plantation_short_rotation", "natural_short_rotation"], "#1e4d2b"),
          ("Long rotation", ["pine_plantation_long_rotation", "hardwood_clearcut_regen"], "#4f8a4a"),
          ("Thinning", ["family_light_thin", "public_thin_restore"], "#9cc47a"),
          ("Selection", ["family_uneven_aged_selection", "public_selection_light"], "#f2a33a"),
          ("Grow only", ["no_management"], "#d9d4c7")]
oc = [("family", "Family"), ("corporate", "Corporate"), ("federal", "Federal"), ("state", "State"), ("local", "Local")]
mix = plan.groupby(["owner_class", "base_prescription"])["acres"].sum()
body = [header("WHAT THE SCHEDULE CHOSE", "Every owner class uses the whole menu")]
bx, bw, by, bh = 128 + 280, 1100, 340, 84
for i, (code, label) in enumerate(oc):
    tot = mix[code].sum()
    segs = [(g, sum(mix[code].get(m, 0.0) for m in members) / tot, col) for g, members, col in groups]
    body.append(p(label, 128, by + i * bh + 14, 260, 24, INK, "right", 600))
    body.append(p(f"{tot / 1000:,.0f}k ac", 128, by + i * bh + 42, 260, 24, MUTED, "right"))
    x = 0.0
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" aria-label="{label} acres by regime family" viewBox="0 0 {bw} {bh - 20}" '
           f'style="position:absolute; left:{bx}px; top:{by + i * bh + 10}px; width:{bw}px; height:{bh - 20}px">']
    for g, f, col in segs:
        svg.append(f'<rect x="{x * bw:.1f}" y="0" width="{f * bw:.1f}" height="{bh - 20}" fill="{col}" stroke="{BG}" stroke-width="2"/>')
        x += f
    svg.append("</svg>")
    body.append("".join(svg))
    x = 0.0
    for g, f, col in segs:
        if f >= 0.07:
            body.append(p(f"{100 * f:.0f}%", bx + x * bw, by + i * bh + 28, f * bw, 24,
                          BG if col in ("#1e4d2b", "#4f8a4a") else INK, "center", 600))
        x += f
body.append(f'<div style="position:absolute; left:{bx}px; top:{by + 5 * bh + 24}px; width:1300px; display:flex; flex-direction:row; gap:32px; flex-wrap:wrap">'
            + "".join(f'<div style="display:flex; flex-direction:row; gap:10px; align-items:center"><div style="width:28px; height:28px; border-radius:4px; background:{c}"></div>'
                      f'<p style="font-size:24px; color:{INK}">{g}</p></div>' for g, _, c in groups) + "</div>")
body.append(footer("Share of each owner class's acres in the chosen plan · short: pine 25 yr, natural 30 yr · long: pine 35 yr, hardwood clearcut"))
grow = plan.loc[plan["base_prescription"] == "no_management", "acres"].sum()
section("choices", body, notes=(
    "What the annealer did with the freedom, on LETO stands. Each bar is one owner class's acres in the chosen plan, split by regime family. "
    "Short rotations are the 25-year pine plantation and the 30-year natural-regeneration clearcut; long rotations the 35-year pine plantation and the hardwood clearcut; thinning the light thin and thin-and-restore; selection the two selection regimes. "
    f"Grow only covers {grow / 1000:,.0f} thousand acres, including the {st['riparian_acres'] / 1000:,.0f} thousand riparian acres that can take nothing else. "
    "Read this with care: the annealer picks whatever matches TPO, not what a family landowner would plausibly do. This answers 'what would it take', not a forecast of owner behaviour."))

# ---------------------------------------------------------------- cut-by-cut
ev = events.copy()
for kk, fr in enumerate(frames):
    year = fr["year"]
    sid = f"cut-{year}"
    imgs = [f'<img src="/_blob/{BLOBS[year]}" alt="FL5 standing volume on LETO stands under the open-menu plan in {year}'
            + (", clearcuts and partial cuts this period" if kk else ", before any cut") +
            '" style="position:absolute; left:96px; top:90px; width:1309px; height:900px; object-fit:contain">']
    side = [f'<p style="font-size:24px; font-weight:600; letter-spacing:2px; color:{KICK}">CUT BY CUT · {kk} OF 10</p>']
    if kk == 0:
        side.append(f'<h2 style="font-family:{SERIF}; font-size:48px; font-weight:600; line-height:1.15; color:{INK}">2022: the forest before any cut</h2>')
    else:
        side.append(f'<h2 style="font-family:{SERIF}; font-size:48px; font-weight:600; line-height:1.15; color:{INK}">{year - 4}–{year}</h2>')
    side.append(f'<div style="display:flex; flex-direction:column; gap:12px">'
                f'<div style="display:flex; flex-direction:row; gap:12px; align-items:center"><div style="width:28px; height:28px; flex:none; background:{CLEARCUT}; border-radius:4px"></div><p style="font-size:24px; color:{INK}">Clearcut, then replanted</p></div>'
                f'<div style="display:flex; flex-direction:row; gap:12px; align-items:center"><div style="width:28px; height:28px; flex:none; background:{PARTIAL}; border-radius:4px"></div><p style="font-size:24px; color:{INK}">Thin or selection cut</p></div>'
                f'<div style="display:flex; flex-direction:column; gap:6px"><div style="width:355px; height:20px; background:linear-gradient(to right, #e3ecca, #9cc47a, #4f8a4a, #1e4d2b); border-radius:4px"></div>'
                f'<div style="display:flex; flex-direction:row; justify-content:space-between"><p style="font-size:24px; color:{MUTED}">0</p><p style="font-size:24px; color:{MUTED}">5,000+ ft³/ac</p></div></div></div>')
    if kk == 0:
        side.append(f'<p style="font-size:24px; line-height:1.35; color:{INK}">Mean standing volume {fr["mean_standing_cuft_ac"]:,.0f} ft³/ac. Each click is the next five years.</p>')
        notes = ("The cut-by-cut step-through starts here: the five counties in 2022 on the v4 rasters, shaded by standing merchantable volume per acre from the same FVS runs the schedule uses. "
                 "Over the next ten slides each period's cuts are painted on: dark red for clearcuts, which FVS replants in the same keyfile, and amber for thins and selection cuts. "
                 "Unlike the October deck, each painted shape is one LETO stand, a contiguous unit, so a decision paints one patch of ground rather than scattered pixels across a county. Riparian units are never cut.")
    else:
        e = ev[ev["cycle"] == kk]
        cc = e[e["cut"] == "clearcut"].drop_duplicates("stand_id")["acres"].sum()
        pc = e[e["cut"] == "partial"].drop_duplicates("stand_id")["acres"].sum()
        top3 = e.drop_duplicates("stand_id").groupby("base_prescription")["acres"].sum().sort_values(ascending=False).head(3)
        side.append(f'<div style="display:flex; flex-direction:column; gap:4px; padding:0 0 0 20px; border-left:4px solid {BAR}">'
                    f'<p style="font-family:{SERIF}; font-size:48px; font-weight:600; line-height:1.1; color:{INK}">{fr["planned_cuft"] / 1e6:.0f} M ft³</p>'
                    f'<p style="font-size:24px; color:{INK}">cut, {pct(fr["deviation_pct"], 1)} vs TPO {tgt / 1e6:.0f} M</p></div>')
        side.append(f'<p style="font-size:24px; line-height:1.35; color:{INK}"><b>{cc / 1000:.0f}k ac</b> clearcut · <b>{pc / 1000:.0f}k ac</b> thinned or selected</p>')
        side.append(f'<p style="font-size:24px; line-height:1.35; color:{MUTED}">{fr["clearcut_stands"]:,} stands clearcut, {fr["partial_stands"]:,} partially cut</p>')
        sw, slot, ym = 355, 355 / 10, 450e6
        strip = [f'<svg xmlns="http://www.w3.org/2000/svg" aria-label="Planned harvest by period, this period highlighted" viewBox="0 0 {sw} 120" style="width:{sw}px; height:120px">']
        for j, v in enumerate(planned):
            h = 120 * v / ym
            strip.append(f'<rect x="{j * slot + 3:.1f}" y="{120 - h:.1f}" width="{slot - 6:.1f}" height="{h:.1f}" rx="2" fill="{BAR if j == kk - 1 else "#c5d3bd"}"/>')
        ty = 120 - 120 * tgt / ym
        strip.append(f'<line x1="0" y1="{ty:.1f}" x2="{sw}" y2="{ty:.1f}" stroke="{TARGET}" stroke-width="3"/></svg>')
        side.append("".join(strip))
        notes = (f"Period {kk}, {year - 4} to {year}. The plan removes {fr['planned_cuft'] / 1e6:.0f} million cubic feet against the {tgt / 1e6:.1f} million target, {pct(fr['deviation_pct'], 1)}. "
                 f"About {cc / 1000:.0f} thousand acres in {fr['clearcut_stands']:,} stands are clearcut and {pc / 1000:.0f} thousand in {fr['partial_stands']:,} stands thinned or selection cut. "
                 f"By acres the busiest regimes this period are {', '.join(f'{PRESC[x].lower()} ({a / 1000:.0f}k ac)' for x, a in top3.items())}. "
                 f"Mean standing volume across the plan's stands is {fr['mean_standing_cuft_ac']:,.0f} cubic feet per acre. "
                 "Clearcuts are read from the operations rendered into each stand's FVS keyfile; the volume removed is FVS's.")
    section(sid, imgs + ['<div style="position:absolute; left:1469px; top:90px; width:355px; height:900px; display:flex; flex-direction:column; gap:24px">'
                         + "".join(side) + "</div>"], notes=notes)

# ---------------------------------------------------------------- takeaways
body = [header("WHAT THIS SAYS", "On repaired ground and real stands, Suwannee comes within reach")]
items = [("Real stands schedule as well as pixels.", f"{STANDS:,} LETO stands reach an even-flow cost of {summary['evenflow_cost']:.2f} and a five-county mean of {pct(summary['landscape_mean_dev_pct'], 1)}, against {BASE['evenflow_cost']:.2f} and {pct(BASE['landscape'], 1)} on published pixels."),
         ("Repaired rasters supply Suwannee.", f"Suwannee plans {suw['plan_pct_of_target']:.0f}% of its TPO total, from {pub_cap.loc['Suwanee', 'plan_pct_of_target']:.0f}%; its ceiling rises from {pub_cap.loc['Suwanee', 'max_pct_of_target']:.0f}% to {suw['max_pct_of_target']:.0f}%."),
         ("Added-back forest enters at its real age.", f"{st['add_back_acres_cells'] / 1000:,.0f}k ac carry a dated age and a young FIA plot; they grow into the later periods instead of being cut as mature."),
         ("The target itself is the open question.", "Suwannee's TPO target is 1.8× FIA's net growth there; meeting it leans on FVS regrowth."),
         ("Next.", "Enforce the minimum harvestable area on small stands, and test Suwannee's removals against FIA EVALID growth and removals.")]
body.append('<div style="position:absolute; left:128px; top:320px; width:1664px; display:flex; flex-direction:column; gap:28px">' + "".join(
    f'<div style="display:flex; flex-direction:row; gap:32px; align-items:baseline"><p style="width:600px; flex:none; font-size:32px; font-weight:600; line-height:1.3; color:{INK}">{a}</p>'
    f'<p style="flex:1; font-size:28px; line-height:1.4; color:{MUTED}">{b}</p></div>' for a, b in items) + "</div>")
body.append(footer(FOOT))
section("takeaways", body, notes=(
    f"First, scheduling on LETO stands, {STANDS:,} contiguous units instead of about 12 thousand county-wide pixel classes, does not cost the annealer its fit: the five-county plan averages {pct(summary['landscape_mean_dev_pct'], 1)} with an even-flow cost of {summary['evenflow_cost']:.2f}. "
    f"Second, the repaired rasters are what lift Suwannee: the repaired ownership raster restores forest Harris had left unowned, and the conservative v4 add-back restores recently cut and regrowing forest. Suwannee goes from {pub_cap.loc['Suwanee', 'plan_pct_of_target']:.0f}% to {suw['plan_pct_of_target']:.0f}% of its 50-year TPO total. "
    "Third, added-back forest now starts at its dated age on a real young FIA plot, so it is supply for the 2040s onward, not standing timber in 2027. "
    "Fourth, the question that remains is the target, not the schedule: TPO's Suwannee average is about 1.8 times FIA's measured net growth. "
    "Caveats: a stand's FVS run is its parent's largest donor plot; small LETO stands are kept and the minimum harvestable area is not enforced; and the annealer chooses what matches TPO, not what owners would choose."))

deck = {"v": 4, "createdOnFiles": {"v": 1, "at": "2026-10-12T04:00:00Z"}, "lists": "css",
        "title": "ARTEMIS · FL5 open menus", "cover": "cover", "order": written,
        "sections": {
            "s1": {"description": "Every owner class may take every regime, now on LETO stands over the v4 rasters.", "start": "cover"},
            "s2": {"description": "The annealed harvest schedule against TPO, landscape, owner groups and counties.", "start": "schedule"},
            "s3": {"description": "Total error, where it sits, supply, and the repaired rasters.", "start": "error"},
            "s4": {"description": "The plan cut by cut, 2022 to 2072.", "start": "cut-2022"},
            "s5": {"description": "What this says and what comes next.", "start": "takeaways"}},
        "faces": {"ibm-plex-sans": {"family": "IBM Plex Sans", "href": "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;600&display=swap"},
                  "source-serif-4": {"family": "Source Serif 4", "href": "https://fonts.googleapis.com/css2?family=Source+Serif+4:wght@400;600&display=swap"}},
        "designSystems": []}
(ROOT / "project/deck.json").write_text(json.dumps(deck, indent=2))
for s in written:
    t = (SL / f"{s}.html").read_text()
    print(s, len(t), t.count("<") // 2)
