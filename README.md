# Variant List Optimizer (`VLOpt`)

**Contour-Regularized Variant List Optimization (`VLOpt`)** compresses hundreds of co-circulating Pango lineages into a concise, ancestor-folded surveillance watchlist (e.g., $\le 12\text{--}20$ variants) using only routine lineage count tables.

By combining the **Taxonomic Profile Right Sizing (TPRS)** combinatorial ancestor-folding formulation (solved via the open-source HiGHS MILP solver in `scipy`) with **volume-normalized temporal contour divergence** (distributional shape, wave timing lag, and relative log-growth velocity), `VLOpt`:
- **Collapses neutral sublineage clutter** (such as 2021 Delta `AY.*` or nested `JN.1.*` siblings that expand and contract along the same normalized trajectory as their parent clade).
- **Detects emerging selective sweeps early** (`BA.2.86`, `JN.1`, `KP.2`/`KP.3`, `XEC`, `XFG`) weeks ahead of fixed prevalence cutoffs.
- **Dynamically right-sizes watchlists** during homogeneous waves via a scale-invariant `Behavior × Support` slot cost (`--slot-cost`) rather than padding slots with low-count noise.

---

## Installation

Requires Python $\ge 3.11$:

```bash
pip install git+https://github.com/NSSAC/variant-list-optimizer.git
```

For local editable development:

```bash
git clone https://github.com/NSSAC/variant-list-optimizer.git
cd variant-list-optimizer
pip install -e .
```

*(Optional: if using the legacy Gurobi solver subcommand `vlopt optimize optimize-ilp`, install with `pip install -e ".[gurobi]"`.)*

---

## Input Table Format

Both `vlopt select` and `select_variant_list()` accept a long-format CSV, `.csv.gz`, TSV, or Parquet table with **3 required columns** and **1 optional location column** (supporting standard CoV-Spectrum / LAPIS and Outbreak.info column names out of the box):

| Role | Accepted Column Names | Description |
| :--- | :--- | :--- |
| **Date** *(required)* | `date`, `collection_date`, `week` | Collection date (`YYYY-MM-DD`, daily or weekly). |
| **Lineage** *(required)* | `lineage`, `variant`, `pangoLineage`, `nextcladePangoLineage` | Pango lineage label (e.g., `JN.1`, `KP.3.1.1`, `XFG`). `Other`/`Unassigned` and $\le 0$ rows are automatically ignored. |
| **Count** *(required)* | `lineage_count`, `count`, `weight`, `sequences`, `abundance` | Sequence count or wastewater relative abundance ($> 0$). |
| **Location** *(optional)* | `fips`, `location`, `division`, `country`, `region`, `state` | Optional geographic key (e.g., `US`, `51`, `VA`, `Switzerland`). **If omitted**, all rows are pooled automatically as a single region. |

---

## Run Modes

`VLOpt` supports two edge-weighting modes and two list-sizing modes:

| Option | Values | Behavior |
| :--- | :--- | :--- |
| **Weighting Mode** (`--mode`) | `contour` *(default)* | Weights parent–child folding cost by sample-size-regularized temporal contour divergence ($\text{JSD} + W_1 + \text{log-velocity}$), collapsing neutral siblings and splitting emerging sweeps. |
| | `static` | Controlled static tree-hop TPRS mode (penalizes every folded phylogenetic tier equally by raw decayed count). |
| **Sizing Mode** (`--dynamic-sizing` / `--fixed-size`) | `--dynamic-sizing` *(default, `--slot-cost 0.004`)* | Treats `--max-variants` as an upper cap $K_{\max}$ and admits a clade only when its `Behavior × Support` gain exceeds `--slot-cost` (recommended range: `0.0035`–`0.0050`). |
| | `--fixed-size` *(or `--slot-cost 0`)* | Forces the solver to return exactly `--max-variants` non-root lineages regardless of diversity. |
| **Recombinant Linking** | `--resolve-recombinants` *(default)* | Attaches `X*` Pango recombinants (`XBB`, `XEC`, `XFG`) to their 3'/Spike parental donor clade rather than the basal root. |

---

## Quick Start: One-Step CLI (`vlopt select`)

### 1. Fetch Public Counts from CoV-Spectrum LAPIS (`curl`) & Select Watchlist
You can pull open GenBank/INSDC lineage counts directly into `lapis_counts.csv` via the public CoV-Spectrum LAPIS v2 endpoint (no API key required; returns `date,nextcladePangoLineage,count`) and feed it straight to `vlopt select`:

```bash
# Example: Fetch open US counts across the H1 2024 JN.1 -> KP.2 / KP.3 / LB.1 transition
curl -fsSL -G "https://lapis.cov-spectrum.org/open/v2/sample/aggregated" \
    --data-urlencode "country=USA" \
    --data-urlencode "dateFrom=2024-01-01" \
    --data-urlencode "dateTo=2024-07-01" \
    --data-urlencode "fields=date,nextcladePangoLineage" \
    --data-urlencode "dataFormat=csv" \
    -o lapis_counts.csv

# Run Contour-Regularized VLOpt directly on the downloaded CSV (no fips column needed)
# --folded-csv defaults to the trailing 26 weeks ending at --end-date (use --folded-weeks 0 for all dates)
vlopt select \
    --input lapis_counts.csv \
    --max-variants 12 \
    --slot-cost 0.004 \
    --output watchlist.json \
    --folded-csv folded_counts.csv
```

*(Note: CoV-Spectrum's unauthenticated `/open/v2/` endpoint serves GenBank/INSDC sequences, which have high coverage in countries like `USA` and sparser coverage in GISAID-only regions; `vlopt select` automatically warns on stderr if the trailing window has `< 150` sequences. To pull state/division-resolved counts in a single file, use `fields=date,nextcladePangoLineage,division` and pass `--location Virginia`.)*

### 2. Multi-Region / US State Surveillance Table
```bash
# Optimize watchlist for HHS Region 3 states (or 'US') as of a specific report date
vlopt select \
    --input variants_states_long.csv.gz \
    --location "10,11,24,42,51,54" \
    --end-date 2024-04-06 \
    --window-weeks 12 \
    --max-variants 15 \
    --slot-cost 0.004 \
    --output watchlist_hhs3.json
```

### 3. Fixed-Size Mode (`K = 20`)
```bash
vlopt select \
    --input variants_states_long.csv.gz \
    --location US \
    --max-variants 20 \
    --fixed-size \
    --output watchlist_fixed20.json
```

---

## Quick Start: Python API (`select_variant_list`)

```python
from variant_list_optimizer import fold_counts_to_watchlist, select_variant_list

res = select_variant_list(
    "lapis_counts.csv",        # DataFrame or path (CSV / TSV / Parquet)
    location=None,             # Optional region filter (uses 'US' if present, else pools all rows)
    end_date=None,             # Optional 'YYYY-MM-DD' cutoff (defaults to latest date)
    window_weeks=12,
    max_variants=12,
    dynamic_sizing=True,
    slot_cost=0.004,
    weighting_mode="contour",
    resolve_recombinants=True,
)

print("Selected watchlist:", res.variants)
print("4-week folded shares:", res.metadata["folded_recent_4w_shares"])

# Optional: fold the input count table into the selected watchlist + 'other'
folded_df = fold_counts_to_watchlist("lapis_counts.csv", res.variants)
```

---

## Advanced: Staged Graph & C++ Solver Pipeline

For large-scale experimental benchmarking or custom graph inspection, the lower-level `make-graph` and `optimize` CLI groups remain available:

1. `vlopt make-graph validate-input -i counts.csv -o obs.parquet`
2. `vlopt make-graph make-variant-graph -i obs.parquet -o unweighted.json --fips-list US --start-date 2024-01-13 --end-date 2024-04-06 --resolve-recombinants`
3. `vlopt make-graph make-weighted-variant-graph -i obs.parquet -g unweighted.json -o weighted.json --reference-date 2024-04-06 --weighting-mode contour`
4. `vlopt optimize optimize-highs -i weighted.json -o list.json --size 20 --max-size --slot-cost 0.004 --penalty-mode contour`

For building the optional C++ greedy/beam-search executables on UVA Rivanna with Conda and Conan, see [docs/setting-up-conda-and-conan.md](docs/setting-up-conda-and-conan.md) and `./scripts/rivanna.sh`.
