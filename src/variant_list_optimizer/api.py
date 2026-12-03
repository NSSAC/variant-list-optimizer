"""High-level in-memory Python API for Variant List Optimizer.

Designed for direct integration into downstream surveillance pipelines such as
`VariantTrackingPublic` without intermediate Parquet/JSON/HDF5 files or C++ binaries.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np
import pandas as pd
from pango_aliasor.aliasor import Aliasor

from .contour import ContourConfig, compute_node_contours
from .make_graph import _expand_fips_tokens, _resolve_parent
from .optimize import compute_assignment_penalty, do_optimize_highs, make_nia


@dataclass
class VariantSelectionResult:
    """Result of running automated variant list selection."""

    variants: list[str]
    assignment: dict[str, str] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "variants": self.variants,
            "assignment": self.assignment,
            "metadata": self.metadata,
        }


def filter_collection_date_typos(
    df: pd.DataFrame,
    gap_days: int = 60,
    tail_frac: float = 0.005,
) -> pd.DataFrame:
    """Remove isolated pre-emergence collection-date typos via backward chaining."""
    if df.empty:
        return df

    weekly = (
        df.assign(week=df["date"].dt.to_period("W").dt.start_time)
        .groupby(["variant", "week"], as_index=False)["weight"]
        .sum()
    )
    weekly = weekly[weekly["weight"] > 0].sort_values(["variant", "week"])

    min_valid_dates: dict[str, pd.Timestamp] = {}
    for var, grp in weekly.groupby("variant", sort=False):
        if len(grp) <= 1:
            continue
        weeks = grp["week"].tolist()
        weights = grp["weight"].to_numpy()
        total_w = float(weights.sum())
        if total_w <= 0:
            continue
        cum_before = np.cumsum(weights) - weights
        cutoff_date = None
        for i in range(len(weeks) - 1, 0, -1):
            gap = (weeks[i] - weeks[i - 1]).days
            if gap > gap_days and (cum_before[i] / total_w) < tail_frac:
                cutoff_date = weeks[i]
                break
        if cutoff_date is not None:
            min_valid_dates[str(var)] = cutoff_date

    if not min_valid_dates:
        return df

    cutoffs = df["variant"].map(min_valid_dates)
    mask = cutoffs.isna() | (df["date"] >= cutoffs)
    return df[mask].copy()


def _load_raw_table(data: pd.DataFrame | str | Path) -> pd.DataFrame:
    """Load a DataFrame or CSV/TSV/Parquet file."""
    if not isinstance(data, (str, Path)):
        return data.copy()
    path = Path(data)
    name_lower = path.name.lower()
    if name_lower.endswith((".parquet", ".pq")):
        return pd.read_parquet(path)
    sep = "\t" if name_lower.endswith((".tsv", ".tsv.gz")) else ","
    return pd.read_csv(path, sep=sep, dtype=str, low_memory=False)


def _match_alias_column(columns: Sequence[str], candidates: Sequence[str]) -> str | None:
    """Return the first matching column name (exact first, then case-insensitive)."""
    col_set = set(columns)
    for cand in candidates:
        if cand in col_set:
            return cand
    lower_map = {c.lower(): c for c in columns}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def _normalize_observation_df(data: pd.DataFrame | str | Path) -> pd.DataFrame:
    """Load and normalize long-format surveillance counts into [date, fips, variant, weight].

    Location (`fips` / `location` / `division` / `country`) is optional: if no location column
    is present, all rows are assigned to a single pooled `"ALL"` bucket.
    """
    df = _load_raw_table(data)

    date_col = _match_alias_column(df.columns, ("date", "collection_date", "week"))
    var_col = _match_alias_column(
        df.columns,
        ("variant", "lineage", "pangoLineage", "nextcladePangoLineage", "pango_lineage"),
    )
    weight_col = _match_alias_column(
        df.columns,
        ("weight", "lineage_count", "count", "sequences", "abundance"),
    )
    loc_col = _match_alias_column(
        df.columns,
        ("fips", "location", "division", "country", "region", "state"),
    )

    missing_roles: list[str] = []
    if date_col is None:
        missing_roles.append("date (e.g. 'date' or 'collection_date')")
    if var_col is None:
        missing_roles.append("lineage (e.g. 'lineage', 'variant', or 'pangoLineage')")
    if weight_col is None:
        missing_roles.append("count (e.g. 'lineage_count', 'count', or 'weight')")
    if missing_roles:
        raise ValueError(f"Input data missing required column(s): {', '.join(missing_roles)}")

    rename_map: dict[str, str] = {}
    if date_col != "date":
        rename_map[date_col] = "date"
    if var_col != "variant":
        rename_map[var_col] = "variant"
    if weight_col != "weight":
        rename_map[weight_col] = "weight"
    if loc_col is not None and loc_col != "fips":
        rename_map[loc_col] = "fips"
    if rename_map:
        df = df.rename(columns=rename_map)

    if "fips" not in df.columns:
        df = df.assign(fips="ALL")

    df = df[["date", "fips", "variant", "weight"]].dropna(subset=["date", "variant"])
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df = df.dropna(subset=["date"])
    df["fips"] = df["fips"].fillna("ALL").astype(str).str.strip()
    df.loc[df["fips"].isin(["", "nan", "None"]), "fips"] = "ALL"
    df["variant"] = df["variant"].astype(str).str.strip()
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce").fillna(0.0)
    ignored_labels = {"", "Other", "other", "Unassigned", "unassigned", "nan", "None"}
    df = df[(df["weight"] > 0) & (~df["variant"].isin(ignored_labels))]
    return df


def fold_counts_to_watchlist(
    data: pd.DataFrame | str | Path,
    selected_variants: Sequence[str],
    *,
    end_date: str | pd.Timestamp | None = None,
    trailing_weeks: int | None = None,
    location: str | Sequence[str] | None = None,
    aliasor: Aliasor | None = None,
    alias_file: str | Path | None = None,
    resolve_recombinants: bool = True,
) -> pd.DataFrame:
    """Fold a long-format lineage count table into `selected_variants` + `'other'` via tree NIA."""
    df = _normalize_observation_df(data)
    if df.empty:
        return pd.DataFrame(columns=["date", "location", "lineage", "lineage_count"])

    if location is not None:
        loc_str = (
            location.strip()
            if isinstance(location, str)
            else ",".join(str(x).strip() for x in location if str(x).strip())
        )
        if loc_str and loc_str.upper() != "ALL":
            tokens_lower = {t.lower() for t in _expand_fips_tokens(loc_str)}
            df = df[df["fips"].str.lower().isin(tokens_lower)].copy()

    if df.empty:
        return pd.DataFrame(columns=["date", "location", "lineage", "lineage_count"])

    ref_end = min(pd.to_datetime(end_date), df["date"].max()) if end_date is not None else df["date"].max()
    if end_date is not None:
        df = df[df["date"] <= ref_end].copy()
    if trailing_weeks is not None and trailing_weeks > 0 and not df.empty:
        cutoff = ref_end - pd.Timedelta(weeks=trailing_weeks)
        df = df[df["date"] >= cutoff].copy()

    if df.empty:
        return pd.DataFrame(columns=["date", "location", "lineage", "lineage_count"])

    if aliasor is None:
        aliasor = Aliasor(str(alias_file) if alias_file is not None else None)

    selected_set = {str(v).strip() for v in selected_variants if str(v).strip() and v != "other"}
    col_map: dict[str, str] = {}
    for lin in df["variant"].unique().tolist():
        if lin in selected_set:
            col_map[lin] = lin
            continue
        visited: set[str] = {lin}
        curr = lin
        mapped = "other"
        while curr != "":
            parent = _resolve_parent(aliasor, curr, resolve_recombinants)
            if parent in visited and parent != "":
                break
            if parent in selected_set:
                mapped = parent
                break
            visited.add(parent)
            curr = parent
        col_map[lin] = mapped

    folded = (
        df.assign(lineage=df["variant"].map(col_map))
        .groupby(["date", "fips", "lineage"], as_index=False)["weight"]
        .sum()
        .rename(columns={"fips": "location", "weight": "lineage_count"})
        .sort_values(["location", "date", "lineage"])
    )
    folded["date"] = folded["date"].dt.strftime("%Y-%m-%d")
    return folded


def select_variant_list(
    data: pd.DataFrame | str | Path,
    *,
    end_date: str | pd.Timestamp | None = None,
    window_weeks: int = 12,
    location: str | Sequence[str] | None = None,
    fips_list: str | Sequence[str] | None = None,
    fallback_fips: str | None = "US",
    min_window_sequences: float = 150.0,
    max_variants: int = 12,
    dynamic_sizing: bool = True,
    slot_cost: float = 0.004,
    weighting_mode: str = "contour",
    temporal_importance_decay: float = 0.1,
    distance_penalty: float = 10.0,
    resolve_recombinants: bool = True,
    filter_date_typos: bool = True,
    aliasor: Aliasor | None = None,
    alias_file: str | Path | None = None,
    contour_config: ContourConfig | None = None,
    timelimit: float = 120.0,
) -> VariantSelectionResult:
    """Select an optimal watchlist of up to `max_variants` Pango lineages in memory.

    Parameters
    ----------
    data:
        Long-format DataFrame or CSV/TSV/Parquet path with date, lineage (`lineage`, `variant`,
        or `pangoLineage`), count (`lineage_count`, `count`, or `weight`), and optional location
        (`fips`, `location`, `division`, or `country`). If no location column is present, all rows
        are pooled automatically.
    end_date:
        Inclusive end date (`YYYY-MM-DD`) of observations to consider. Defaults to max date in `data`.
    window_weeks:
        Trailing lookback window in weeks used for contour estimation (default: 12).
    location / fips_list:
        Comma-separated string or sequence of target location/FIPS codes (e.g., `"51"`, `["51", "24"]`,
        `"US"`, `"Switzerland"`). If `None`, uses `"US"` if available, else pools all rows.
    fallback_fips:
        Fallback location code (default `"US"`, or `"ALL"` if `"US"` is absent) used when the
        requested location has fewer than `min_window_sequences` total sequences in the window.
    max_variants:
        Maximum number of non-root Pango variants to return (default: 12).
    dynamic_sizing:
        If True (default), uses dynamic right-sizing with `slot_cost` so low-diversity waves return
        fewer than `max_variants` variants rather than parking slots on minor noise lineages.
    slot_cost:
        Dimensionless Behavior x Support threshold when `dynamic_sizing=True` (default: 0.004).
    weighting_mode:
        `"contour"` (default) or `"static"`.
    """
    if fips_list is None and location is not None:
        fips_list = location
    df = _normalize_observation_df(data)
    if df.empty:
        return VariantSelectionResult(variants=[], metadata={"reason": "empty_input_data"})

    max_obs_ts = df["date"].max()
    if end_date is not None:
        requested_end_ts = pd.to_datetime(end_date)
        end_ts = min(requested_end_ts, max_obs_ts)
    else:
        end_ts = max_obs_ts

    # Make end_date inclusive of observations on end_date itself
    exclusive_end_ts = end_ts + pd.Timedelta(days=1)
    start_ts = exclusive_end_ts - pd.Timedelta(weeks=window_weeks)
    start_str = start_ts.strftime("%Y-%m-%d")
    end_str = exclusive_end_ts.strftime("%Y-%m-%d")

    has_us_row = "US" in set(df["fips"].unique())
    if fips_list is None:
        requested_fips_str = "US" if has_us_row else "ALL"
    elif isinstance(fips_list, str):
        requested_fips_str = fips_list.strip()
    else:
        requested_fips_str = ",".join(str(x).strip() for x in fips_list if str(x).strip())

    eff_fallback = fallback_fips
    if eff_fallback == "US" and not has_us_row:
        eff_fallback = "ALL"

    typo_lookback_start = start_ts - pd.Timedelta(days=180)

    def _subset_by_fips(fips_spec: str) -> pd.DataFrame:
        sub_time = df[(df["date"] >= typo_lookback_start) & (df["date"] < exclusive_end_ts)]
        if fips_spec.upper() == "ALL" or not fips_spec:
            sub = sub_time[sub_time["fips"] != "US"].copy() if has_us_row else sub_time.copy()
        else:
            tokens = _expand_fips_tokens(fips_spec)
            tokens_lower = {t.lower() for t in tokens}
            sub = sub_time[sub_time["fips"].str.lower().isin(tokens_lower)].copy()
        if filter_date_typos and not sub.empty:
            sub = filter_collection_date_typos(sub)
        return sub[(sub["date"] >= start_ts) & (sub["date"] < exclusive_end_ts)].copy()

    df_win = _subset_by_fips(requested_fips_str)
    win_seqs = float(df_win["weight"].sum())
    used_fallback = False
    effective_fips_str = requested_fips_str

    if (
        win_seqs < min_window_sequences
        and eff_fallback
        and requested_fips_str.upper() != eff_fallback.upper()
        and (eff_fallback.upper() == "ALL" or eff_fallback in set(df["fips"].unique()))
    ):
        df_fallback = _subset_by_fips(eff_fallback)
        if float(df_fallback["weight"].sum()) > win_seqs:
            df_win = df_fallback
            win_seqs = float(df_win["weight"].sum())
            effective_fips_str = eff_fallback
            used_fallback = True

    if df_win.empty or win_seqs <= 0:
        return VariantSelectionResult(
            variants=[],
            metadata={
                "start_date": start_str,
                "end_date": end_ts.strftime("%Y-%m-%d"),
                "requested_fips": requested_fips_str,
                "effective_fips": effective_fips_str,
                "window_sequences": 0.0,
                "low_surveillance_warning": True,
                "reason": "no_sequences_in_window",
            },
        )

    if aliasor is None:
        aliasor = Aliasor(str(alias_file) if alias_file is not None else None)

    # Build rooted Pango hierarchy G over observed variants in the window
    G = nx.DiGraph()
    G.graph["start_date"] = start_str
    G.graph["end_date"] = end_str
    G.graph["weighting_mode"] = weighting_mode

    seen_variants = df_win["variant"].unique().tolist()
    for child in seen_variants:
        visited: set[str] = {child}
        curr = child
        while curr != "":
            parent = _resolve_parent(aliasor, curr, resolve_recombinants)
            if parent in visited and parent != "":
                parent = ""
            visited.add(parent)
            if G.in_degree(curr) == 0 if curr in G else True:
                G.add_edge(parent, curr)
            curr = parent

    ilp_target_size = max(2, int(max_variants) + 1)  # +1 for mandatory root ""

    if weighting_mode == "contour":
        cfg = contour_config or ContourConfig(temporal_decay_prev=0.25)
        compute_node_contours(
            df_win,
            G,
            reference_date=end_str,
            config=cfg,
            legacy_decay=False,
        )
        eff_slot_cost = float(slot_cost) if dynamic_sizing else 0.0
        selected_raw = do_optimize_highs(
            size=ilp_target_size,
            G=G,
            distance_penalty=1.0,
            penalty_mode="contour",
            timelimit=timelimit,
            slot_cost=eff_slot_cost,
            max_size=dynamic_sizing,
        )
        pen_mat = compute_assignment_penalty(G, 1.0, penalty_mode="contour")
        nia_map = make_nia(selected_raw, G, 1.0, pen_mat)
    else:
        time_unit = 30.0 * 24.0 * 3600.0
        df_b = df_win.copy()
        df_b["time"] = np.abs((exclusive_end_ts - df_b["date"]).dt.total_seconds()) / time_unit
        df_b["imp"] = (temporal_importance_decay ** df_b["time"]) * df_b["weight"]
        imp_map = df_b.groupby("variant")["imp"].sum().to_dict()
        for n in G.nodes():
            G.nodes[n]["importance"] = float(imp_map.get(n, 0.0))
        for u, v in G.edges():
            G.edges[u, v]["distance"] = 1.0
        eff_slot_cost = float(slot_cost) if dynamic_sizing else 0.0
        selected_raw = do_optimize_highs(
            size=ilp_target_size,
            G=G,
            distance_penalty=distance_penalty,
            penalty_mode="static",
            timelimit=timelimit,
            slot_cost=eff_slot_cost,
            max_size=dynamic_sizing,
        )
        pen_mat = compute_assignment_penalty(G, distance_penalty, penalty_mode="static")
        nia_map = make_nia(selected_raw, G, distance_penalty, pen_mat)

    # Filter out basal root "" (and obsolete zero-direct basal trunks like "B", "B.1")
    recent_cutoff = exclusive_end_ts - pd.Timedelta(weeks=4)
    recent_counts = (
        df_win[df_win["date"] >= recent_cutoff]
        .groupby("variant")["weight"]
        .sum()
        .to_dict()
    )
    total_recent = max(1.0, float(sum(recent_counts.values())))
    direct_win_counts = df_win.groupby("variant")["weight"].sum().to_dict()

    basal_umbrellas = {"", "A", "B", "B.1", "B.1.1"}
    filtered_variants: list[str] = []
    for v in selected_raw:
        if v == "":
            continue
        if v in basal_umbrellas and (direct_win_counts.get(v, 0.0) / win_seqs) < 0.01:
            continue
        filtered_variants.append(v)

    # Compute folded recent share per selected variant for clean ordering
    assignment: dict[str, str] = {}
    folded_recent_counts: dict[str, float] = {v: 0.0 for v in filtered_variants}
    valid_set = set(filtered_variants)
    for node, info in nia_map.items():
        if node == "":
            continue
        target = info.nia if info.nia in valid_set else "other"
        assignment[node] = target
        if target in folded_recent_counts:
            folded_recent_counts[target] += float(recent_counts.get(node, 0.0))

    # Order variants reproducibly by folded recent share (descending), breaking ties alphabetically
    ordered_variants = sorted(
        filtered_variants,
        key=lambda v: (-folded_recent_counts.get(v, 0.0), v),
    )

    folded_shares = {
        v: round(folded_recent_counts.get(v, 0.0) / total_recent, 4)
        for v in ordered_variants
    }

    metadata: dict[str, Any] = {
        "start_date": start_str,
        "end_date": end_ts.strftime("%Y-%m-%d"),
        "window_weeks": window_weeks,
        "requested_fips": requested_fips_str,
        "effective_fips": effective_fips_str,
        "used_fallback_fips": used_fallback,
        "window_sequences": round(win_seqs, 1),
        "low_surveillance_warning": bool(win_seqs < min_window_sequences),
        "observed_lineages_in_window": len(seen_variants),
        "max_variants": max_variants,
        "returned_variants_count": len(ordered_variants),
        "dynamic_sizing": dynamic_sizing,
        "slot_cost": float(slot_cost) if dynamic_sizing else 0.0,
        "weighting_mode": weighting_mode,
        "folded_recent_4w_shares": folded_shares,
    }

    return VariantSelectionResult(
        variants=ordered_variants,
        assignment=assignment,
        metadata=metadata,
    )
