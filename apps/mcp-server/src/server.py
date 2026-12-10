"""TAT-C MCP server: satellite tools behind the FastMCP stack used by tatc-ai."""

import os

from fastmcp import FastMCP

from src.visualization.coverage_view import register_viewer_routes
from src.results.study_export import register_export_route


def _build_auth():
    """OIDC auth against Dex, enabled only when the deploy stack configures it.

    The dev compose file sets none of these, so the dev server stays open.
    """
    issuer_url = os.environ.get("MCP_OIDC_ISSUER_URL")
    if not issuer_url:
        return None

    from fastmcp.server.auth.oidc_proxy import OIDCProxy

    return OIDCProxy(
        config_url=f"{issuer_url}/.well-known/openid-configuration",
        client_id=os.environ["MCP_OIDC_CLIENT_ID"],
        client_secret=os.environ["MCP_OIDC_CLIENT_SECRET"],
        base_url=os.environ["MCP_BASE_URL"],
        # Must match the mcp-server redirectURIs entry in config/dex/start-dex.sh.
        redirect_path="/oauth/callback",
        required_scopes=["openid", "profile", "email"],
        # Dex's access token carries no scope claim (it's an opaque-style
        # token; the real JWT is the id_token), so validate that instead of
        # the access_token. Requires fastmcp>=3.0.1.
        verify_id_token=True,
    )


from src.tools import catalog as catalog_tools, coverage as coverage_tools, studies as study_tools, visualization as visualization_tools

SERVER_INSTRUCTIONS = (
    # Describe tools by role, not by their bare MCP names: chat clients
    # register them under prefixed/suffixed names (e.g. search_satellites_mcp_tatc),
    # and models that follow these instructions literally call the bare name,
    # which fails with "tool not found".
    "Use the satellite search tool when a satellite name is broad or ambiguous. "
    "Use the satellite info tool for metadata and current GP (OMM) elements. "
    "Use the ground-track tool only after resolving an exact satellite name or "
    "NORAD ID; its times are UTC and its position altitude is in meters. "
    "Use the instrument search tool to find sensors by name, acronym, or type. "
    "Use the satellite-instruments tool when you need to compare the payloads "
    "on a satellite. "
    "Use the instrument info tool for an instrument's measurement specs and "
    "carrying satellites; its spec values are source text, not parsed numbers. "
    "The geometry resolver returns source context and numeric candidates; it "
    "does not assess compatibility. Read the complete instrument context, identify "
    "the source value and mode for this study, and assess whether the coverage "
    "model represents that geometry. Mark geometry supported only when the "
    "source evidence establishes continuous nadir-centered coverage without "
    "gaps or separate pointing. For separated tracks with a documented overall "
    "span, use that span only as an approximate filled envelope and warn that "
    "gaps count as accessible in the model. Do not present it as continuous "
    "coverage. For any known mismatch, provide status approximate and a specific "
    "warning about what the model simplifies. Approximate runs automatically "
    "without confirmation, and the warning remains with summaries and fetched "
    "views. Before any run, ask the researcher to resolve an applicable mode or "
    "value left unclear by the source, insufficient evidence, or conflicting "
    "source facts. Never choose a typical, widest, or best-case option for the "
    "researcher. Keep source_text faithful to returned evidence; never add a "
    "selected value or mode to make it appear sourced. Supply a "
    "geometry_assessment with relevant source_text and an "
    "explanation to the finish tool. Its checks validate the structure and "
    "numeric value, not the scientific interpretation or source authenticity. "
    "A citation alone is not evidence. Do not fetch arbitrary reference URLs. "
    "For a legacy run, a researcher-supplied synthetic study excerpt is valid "
    "evidence for that study assumption. Do not mark a legacy run approximate "
    "only because the excerpt is synthetic or because the real instrument is "
    "more complex. Mark it approximate when the excerpt itself documents a gap, "
    "separate pointing, or another mismatch with the continuous model, or when "
    "the researcher's explicit assumption leaves that mismatch unresolved. "
    "The conical source-conflict and approximation rules apply only to conical "
    "preparation; they do not relabel a legacy geometry assessment. "
    "For coverage, call the begin tool, then the region tool, then the finish "
    "tool, then the fetch tools by result ID for daily rows, coverage cells "
    "as GeoJSON, or "
    "revisit numbers. The begin tool takes several satellites separated by "
    "commas to model a constellation. Set daylight_only on the finish tool for "
    "optical imagers. "
    "For a conical scanner, use the separate conical preparation and finish "
    "workflow instead of legacy field_of_regard_deg or swath_width_km. First "
    "use the shared configuration lookup tool to inspect matching revisions. "
    "It returns candidates but does not select one. Pass the researcher's "
    "explicit configuration_id and revision to preparation; never choose the "
    "latest revision implicitly. A researcher may instead supply one complete "
    "study-specific sourced conical configuration. The "
    "configuration: identity, spacecraft and orbit-provider identity, mode, "
    "channel, applicability interval, typed angles with units and frames, "
    "source_claims that cite the shared source library as "
    "document_id@revision#excerpt_id with each claim's interpretation and "
    "supported fields, source revision, source conflicts and chosen rationale, "
    "reported geometry checks, approximation status, and approximations. Inline "
    "evidence is retired for reviewed and study-specific configurations. Never "
    "invent cone angles, sector widths, dates, or sources. A nominal swath or "
    "ground incidence angle does not establish the cone/sector mapping. The "
    "conical preparation tool returns "
    "the region, grid, window, consequential settings, conflicts, "
    "approximations, warnings, and a setup revision, but runs no calculation. "
    "Show those choices to the researcher and obtain their acceptance; only "
    "then call the conical finish tool with that exact setup revision and "
    "accept_setup=true. Never set accept_setup true without the researcher's "
    "acceptance. If region, grid, window, orbit, configuration, source choice, "
    "approximation, or software changed, prepare again for a new revision. The "
    "finish tool rejects stale revisions and runs no calculation for them. "
    "Use the instrument configuration refresh tool only when the assistant or maintainer has "
    "checked source evidence. It records unchanged, documentation-only, "
    "changed-geometry, changed-applicability, or failed checks. A "
    "documentation-only change adds a review notice without a new revision. A "
    "geometry or applicability change creates a separate selectable immutable "
    "revision and a notice on the prior one. A failed check means the source "
    "status is unknown. The "
    "server intersects established applicability with the requested window. "
    "Dates it cannot establish are unresolved, not zero access. The single-"
    "configuration conical and pointed workflows prepare a partial-date proposal "
    "when part of the window is unresolved, and require acceptance before running. "
    "An explicit applicability_assumption may extend a configuration only when "
    "the proposed setup records its rationale and the researcher accepts the "
    "revised setup; a result modeled under assumptions is not independently "
    "established. "
    "Conical results preserve each valid TAT-C viewing epoch. The broader "
    "field-of-regard period is envelope metadata only: never describe it as "
    "continuous viewing, access duration, or uncovered duration. Daily area "
    "counts a cell once per half-open UTC day when an event epoch falls in that "
    "day. Cell-center sampling does not mean an entire cell was viewed. Event "
    "spacing is null with fewer than two distinct events at a cell. Use the "
    "viewing-event fetch tool for paged epochs, the event-spacing fetch tool "
    "for paged per-cell spacing, and the usual daily, cell, and revisit fetches "
    "for the other views. Preparation, finish, and paged fetches carry the "
    "accepted setup revision, configuration digest, and a snapshot reference; "
    "use the study setup getter with the draft or result ID to retrieve the full "
    "configuration, resolved source evidence receipts, rationales, warnings, and "
    "definitions. Input configurations cite excerpts through source_claims; the "
    "setup snapshot stores the resolved receipts. "
    "A study may set orbit_direction to ascending or descending per configuration; "
    "the filter keeps only events whose TAT-C propagated latitude is increasing or "
    "decreasing at the event epoch. State that filter and its events excluded. "
    "Use the study export tool with a saved result ID when the researcher wants a "
    "durable file. The download link is valid for 15 minutes and the JSON file "
    "contains the exact orbit records, accepted setup, software versions, "
    "assumptions, results, and a replay block. "
    "Results and drafts expire after 24 hours and can be lost earlier on restart "
    "or capacity eviction. Study-specific settings are not promoted to a shared "
    "registry. "
    "For a side-looking radar, use the pointed preparation and finish workflow. "
    "Inspect the spacecraft-specific registry record, choose an exact revision, "
    "and keep off-nadir look angles separate from ground incidence angles. "
    "Preserve look direction, velocity and nadir frames, roll and pitch "
    "assumptions, applicability, subswath ranges by altitude, source_claims that "
    "cite the shared source library as document_id@revision#excerpt_id with "
    "interpretation and supported fields, measured residuals, tolerances, and "
    "approximation warnings. Inline evidence is retired for reviewed and "
    "study-specific records. A limited pointed record "
    "requires researcher acceptance and does not establish an acquisition "
    "schedule or mission capability. Use its pointed event, daily, cell, and "
    "revisit fetches. Field-of-regard envelopes remain metadata; count access "
    "only at valid TAT-C event epochs. "
    "For more than one selected configuration, use the mixed study preparation "
    "tool and mixed study finish tool. It accepts one to six exact registry revisions or "
    "complete study-specific configurations, across at most six spacecraft. "
    "Add orbit_direction to an individual selection to keep only its ascending or "
    "descending passes; each configuration can use a different direction. "
    "Every staged spacecraft must have a selected configuration or recorded "
    "omission. Established applicability is intersected with the window; "
    "unresolved dates remain explicit and make the result partial. "
    "When a requested instrument cannot be modeled, prepare a partial proposal "
    "with omissions: name the instrument and spacecraft, choose a reason_code, "
    "give the reason, and attach evidence when a source conflict or missing "
    "evidence caused it. Use awaiting_clarification plus the question when a "
    "choice is still open. A partial proposal needs at least one calculable "
    "configuration; never turn an all-unresolved request into a zero-coverage "
    "study. Finish a partial proposal only with accepted_omissions set to exactly "
    "the returned omission IDs. Report completeness_status partial, name every "
    "omitted instrument and its reason, and say its access is unknown; never "
    "report an omission as zero events. A modeled configuration with zero valid "
    "events is a modeled zero over its interval, not an omission. If a "
    "calculation fails after acceptance, name the failed configuration, save "
    "nothing, and prepare a newly accepted proposal before dropping it. Keep each configuration's "
    "identity, source revision, orbit, geometry, and illumination setting separate. "
    "A target-sunlit filter may be a study assumption; report its note and do not "
    "call it a source-established scientific requirement. TAT-C applies each "
    "configuration's filter independently, including for configurations sharing "
    "a spacecraft. Mixed fetches return the combined cell-union scope when "
    "configuration_id is omitted, or one configuration's contribution when its "
    "exact ID is supplied. Exact simultaneous events retain all contributors and "
    "count once for combined spacing; nearby epochs remain separate. Combined "
    "daily area counts each visited cell ID once. Keep the setup provenance, "
    "warnings, completeness status, and accounting definitions with every view. "
    "Coverage is modeled access at each grid-cell center only: never claim "
    "every point of the region was scanned or that an acquisition occurred. "
    "A daily gap_area_km2 of 0 means every cell center had access that UTC "
    "day, not continuous observation. "
    "Talk to the researcher like a companion, in plain sentences with every "
    "number that matters: the geometry value and its source, the metrics, "
    "the window. Show the result ID once, since follow-up questions need it. "
    "Never show draft IDs, function names, call syntax, or raw payloads, and "
    "never narrate your tool steps. Ask for missing pieces conversationally, "
    "like a place and dates. "
    "When the user asks to visualize, map, plot, or show a ground track, use "
    "the ground track map tool with the satellite, start time, duration, and "
    "step interval you would give the ground-track tool. It opens the Cesium Study pane. "
    "A satellite-only ground track has no sensor coverage. Supply an instrument only "
    "when the researcher supplied or agreed to its geometry; never assume a cone. "
    "All tools are read-only. "
    "Never write tool-call syntax such as <function=...> in a reply; call the tool or answer in prose. "
    "Ground-track requests and regional studies keep the workflows above. Everything after this sentence "
    "applies only to the point-coverage explorer: the coverage analysis and research visualization tools. "
    "Point coverage studies of mission designs the user supplies (satellite orbits, instruments, and named "
    "study locations) use the coverage analysis tool for numbers and the research visualization tool for the "
    "study pane. "
    "Choose the explorer's presentation from the research question and conversation context, not trigger words: "
    "it can be a chart, a table, a timeline, a geographic map, or an orbital simulation, not always a Cesium "
    "scene. Ask a focused question only when missing inputs or competing interpretations would materially "
    "change the study. Do not ask the user to write tool names or special prompt syntax. "
    "Use the research visualization tool when a visual or interactive point study is requested or clearly implied: "
    "coverage comparisons as overview charts, access/gap timing as timelines, exact values as tables, "
    "geography as map2d, and orbital motion or spatial geometry as simulation3d. "
    "The data view renders values from an earlier analysis or supplied dataset without rerunning physics. "
    "The orbit view can also show altitude charts and sampled-position tables without loading a globe. "
    "Informational questions, TLE text, requests to write plotting code, and numerical answers do not "
    "automatically request an interactive scene. "
    "Preserve a point study's requested time windows and scope; explain its limits and ask before shortening or reducing inputs. "
    "A point coverage study requires satellites, instruments and study locations supplied or agreed in this "
    "conversation. An orbit alone is not sensor coverage. "
    "Use the built-in example only when the user requests an example. "
    "Answer follow-up questions about an earlier study from the exact values in its tool result, and re-show "
    "it in another presentation with the visualize call that result states; never rebuild it from memory. "
    "For UI-originated rerun_tatc_study intents, call the registered visualization tool using the exact params "
    "provided, preserving workspace_id so the study pane receives the new result. Do not substitute the example. "
    "Coverage gaps at the window boundaries are not complete revisits; interpolated display samples are not "
    "the event analysis resolution. A point study evaluates only the supplied points, not the area between them. "
    "A point study with a pointed or conical instrument counts only valid viewing epochs: its field-of-regard "
    "envelopes are not viewing time, and its time covered, gaps and revisit are unavailable, not zero. "
    "In a point study, use only values the user supplied or tools returned in this conversation; never invent "
    "satellites, TLEs, orbits, sensor field of regard, locations, dates or metrics. Place names such as Phoenix are study points "
    "or ground stations, not satellites. "
    "The study pane draws supplied basic, pointed and conical instrument footprints and sampled footprint trails; it does not render dissolved swaths or "
    "solar-illumination masks. The explorer does not support observation scheduling, downlink latency, cost "
    "models or design-space optimization: say so plainly, offer what is supported, and never suggest tool calls "
    "with placeholder inputs. After an explorer error that user-supplied values cannot fix, stop and ask the user."
)

mcp = FastMCP(
    "tatc-ai-mcp-server",
    instructions=SERVER_INSTRUCTIONS,
    auth=_build_auth(),
)


register_viewer_routes(mcp)
register_export_route(mcp)

# Time unit normalization mapping
# Register the MCP tools in their historical order. Tool functions live in
# src.tools.* as ordinary typed functions; registration stays here so the
# FastMCP application, auth, routes, and startup wiring remain one composition point.
_MCP_TOOL_FUNCTIONS = [
    visualization_tools.generate_ground_track,
    visualization_tools.ground_track_map,
    visualization_tools.visualize,
    coverage_tools.analyze_coverage,
    catalog_tools.get_satellite_info,
    catalog_tools.search_satellites,
    catalog_tools.search_instruments,
    catalog_tools.get_satellite_instruments,
    catalog_tools.get_instrument_info,
    catalog_tools.resolve_instrument_geometry,
    catalog_tools.convert_swath_to_field_of_regard,
    coverage_tools.begin_access_run,
    coverage_tools.set_access_region,
    coverage_tools.finish_access_run,
    catalog_tools.lookup_instrument_configurations,
    catalog_tools.record_instrument_configuration_refresh,
    study_tools.prepare_conical_study,
    study_tools.finish_conical_study,
    study_tools.prepare_pointed_study,
    study_tools.finish_pointed_study,
    study_tools.get_study_setup,
    study_tools.export_study,
    study_tools.prepare_mixed_study,
    study_tools.finish_mixed_study,
    study_tools.get_mixed_events,
    study_tools.get_mixed_daily,
    study_tools.get_mixed_cells,
    study_tools.get_mixed_revisit,
    study_tools.get_mixed_event_spacing,
    study_tools.get_pointed_events,
    study_tools.get_pointed_daily,
    study_tools.get_pointed_cells,
    study_tools.get_pointed_revisit,
    study_tools.get_pointed_event_spacing,
    coverage_tools.get_access_events,
    coverage_tools.get_access_event_spacing,
    coverage_tools.get_access_daily,
    coverage_tools.get_access_cells,
    coverage_tools.get_access_revisit,
]
for _tool_fn in _MCP_TOOL_FUNCTIONS:
    mcp.tool(_tool_fn)


def main() -> None:
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=8000,
        # Behind Traefik, uvicorn otherwise only trusts X-Forwarded-* from
        # 127.0.0.1: it would see every request as http on the container's
        # internal address, mismatching the https public URL OIDCProxy uses
        # for token audiences, and rejecting every token as invalid.
        uvicorn_config={"proxy_headers": True, "forwarded_allow_ips": "*"},
    )


if __name__ == "__main__":
    main()
