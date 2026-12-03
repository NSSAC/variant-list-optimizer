"""Command line interface."""

from __future__ import annotations

import json
from pathlib import Path

import click

from .api import fold_counts_to_watchlist, select_variant_list
from .make_graph import make_graph
from .optimize import optimize


@click.group()
def cli():
    """Variant List Optimizer (`vlopt`)."""


@cli.command("select")
@click.option(
    "-i",
    "--input",
    "input_file",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, path_type=Path),
    required=True,
    help="Input lineage count table (CSV, .csv.gz, TSV, or Parquet) with date, lineage, and count columns (location/fips optional).",
)
@click.option(
    "-o",
    "--output",
    "output_file",
    type=click.Path(file_okay=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional JSON output path for selected variants, ancestor assignment map, and metadata (prints to stdout if omitted).",
)
@click.option(
    "--folded-csv",
    "folded_csv",
    type=click.Path(file_okay=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional CSV path to write ancestor-folded counts ([date, location, lineage, lineage_count]) for the selected watchlist.",
)
@click.option(
    "--folded-weeks",
    type=int,
    default=26,
    show_default=True,
    help="Trailing weeks prior to --end-date included in --folded-csv (set 0 to keep all historical dates).",
)
@click.option(
    "-l",
    "--location",
    "--fips-list",
    "location",
    type=str,
    default=None,
    help="Comma-separated location/FIPS filter (e.g. 'US', '51,24', 'Virginia'). Defaults to 'US' if present, else pools all rows.",
)
@click.option(
    "--fallback-location",
    type=str,
    default="US",
    show_default=True,
    help="Fallback location bucket if the requested location has fewer than --min-sequences observations (use '' to disable).",
)
@click.option(
    "--min-sequences",
    type=float,
    default=150.0,
    show_default=True,
    help="Minimum window sequence count before warning or falling back to --fallback-location.",
)
@click.option(
    "--end-date",
    type=str,
    default=None,
    help="Inclusive end date (YYYY-MM-DD). Defaults to the latest date in --input.",
)
@click.option(
    "--window-weeks",
    type=int,
    default=12,
    show_default=True,
    help="Trailing lookback window in weeks used for contour estimation.",
)
@click.option(
    "-k",
    "--max-variants",
    type=int,
    default=12,
    show_default=True,
    help="Maximum number of non-root Pango variants to select.",
)
@click.option(
    "--slot-cost",
    type=float,
    default=0.004,
    show_default=True,
    help="Dimensionless Behavior x Support threshold per watchlist slot in dynamic sizing mode (0 disables dynamic pruning).",
)
@click.option(
    "--dynamic-sizing/--fixed-size",
    default=True,
    show_default=True,
    help="Contract watchlist below --max-variants during low-diversity waves (--dynamic-sizing) or force exact size (--fixed-size).",
)
@click.option(
    "--mode",
    "weighting_mode",
    type=click.Choice(["contour", "static"], case_sensitive=False),
    default="contour",
    show_default=True,
    help="Edge weighting mode: epidemiological trajectory contour divergence ('contour') or static tree-hop ablation ('static').",
)
@click.option(
    "--alias-file",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional local Pango alias_key.json (fetches online via pango_aliasor if omitted).",
)
@click.option(
    "--resolve-recombinants/--no-resolve-recombinants",
    default=True,
    show_default=True,
    help="Link X* Pango recombinants to their primary parental donor clade.",
)
@click.option(
    "--filter-date-typos/--no-filter-date-typos",
    default=True,
    show_default=True,
    help="Filter isolated pre-emergence metadata collection-date typos (>60-day zero gap).",
)
def select_cmd(
    input_file: Path,
    output_file: Path | None,
    folded_csv: Path | None,
    folded_weeks: int,
    location: str | None,
    fallback_location: str,
    min_sequences: float,
    end_date: str | None,
    window_weeks: int,
    max_variants: int,
    slot_cost: float,
    dynamic_sizing: bool,
    weighting_mode: str,
    alias_file: Path | None,
    resolve_recombinants: bool,
    filter_date_typos: bool,
) -> None:
    """Select an ancestor-folded variant watchlist in one step from a lineage count table."""
    eff_dynamic = dynamic_sizing and (slot_cost > 0.0)
    res = select_variant_list(
        input_file,
        end_date=end_date,
        window_weeks=window_weeks,
        location=location,
        fallback_fips=fallback_location if fallback_location else None,
        min_window_sequences=min_sequences,
        max_variants=max_variants,
        dynamic_sizing=eff_dynamic,
        slot_cost=slot_cost,
        weighting_mode=weighting_mode.lower(),
        resolve_recombinants=resolve_recombinants,
        filter_date_typos=filter_date_typos,
        alias_file=alias_file,
    )

    if res.metadata.get("low_surveillance_warning"):
        win_n = res.metadata.get("window_sequences", 0.0)
        s_dt = res.metadata.get("start_date", "?")
        e_dt = res.metadata.get("end_date", "?")
        loc_eff = res.metadata.get("effective_fips", "ALL")
        click.secho(
            f"WARNING: Low surveillance volume in window [{s_dt}..{e_dt}] for '{loc_eff}' "
            f"({win_n:.0f} sequences < min_sequences={min_sequences:.0f}). "
            "Check date coverage or specify an earlier --end-date / broader --location.",
            fg="yellow",
            err=True,
        )

    payload = json.dumps(res.to_dict(), indent=2)
    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(payload + "\n", encoding="utf-8")
        click.echo(
            f"Selected {len(res.variants)} variants -> {output_file}: {', '.join(res.variants)}",
            err=True,
        )
    else:
        click.echo(payload)

    if folded_csv is not None:
        folded_df = fold_counts_to_watchlist(
            input_file,
            res.variants,
            end_date=res.metadata.get("end_date"),
            trailing_weeks=folded_weeks if folded_weeks > 0 else None,
            location=location,
            alias_file=alias_file,
            resolve_recombinants=resolve_recombinants,
        )
        folded_csv.parent.mkdir(parents=True, exist_ok=True)
        folded_df.to_csv(folded_csv, index=False)
        click.echo(f"Wrote ancestor-folded counts ({len(folded_df):,} rows) -> {folded_csv}", err=True)


cli.add_command(make_graph)
cli.add_command(optimize)
