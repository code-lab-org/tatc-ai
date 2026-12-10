# TATC capabilities and visualization gaps

This document separates what the TAT-C AI MCP server computes with TAT-C 3.6.0 today, what the Cesium Study pane displays, and which public TAT-C capabilities remain in the backlog. All API paths below use TAT-C 3.6.0 public top-level exports (`tatc.analysis`, `tatc.generation`, `tatc.schemas`, `tatc.utils`).

## Server compute and Study pane display today

### Used on the server and displayed in the Study pane

| TATC 3.6.0 public API | Server compute | Study pane display |
| --- | --- | --- |
| `tatc.analysis.collect_observations` | Point studies (`analyze_coverage`, `visualize(view="coverage")`) | Results charts, observation/gap timeline, tables, CSV and study JSON downloads, Cesium 2D/3D orbits and observation links |
| `tatc.analysis.collect_ground_track` | Point-study sampled footprints and trails (`visualize(view="coverage")`) for supplied basic, pointed, and conical instruments; optional 60-degree footprints in `generate_ground_track` | Instantaneous sampled footprints (preserving polygon holes, scan sectors, and antimeridian splits) and optional sampled footprint trails; numerical GeoJSON output in `generate_ground_track` |
| `tatc.analysis.compute_ground_track` | Dissolved sampled footprints for explicit basic, pointed, or conical instruments (`ground_track_map`, `visualize(view="ground_track")`) | Cesium 2D/3D dissolved footprint area (per-window or per-orbit groups) and GeoJSON export |
| `tatc.analysis.collect_orbit_track` (WGS84) | Sampled WGS84 satellite positions in `generate_ground_track` and `ground_track_map` (`src/coverage/tatc_integration.py`) | Sampled orbit/ground-track line and position table in `ground_track_map` / `visualize(view="ground_track")` |
| `tatc.schemas.Satellite` (any TATC orbit type) | Point-coverage scenarios | Orbit tracks in Cesium (`visualize(view="orbit")` and `visualize(view="coverage")` sample WGS84 positions from `orbit.to_gp_orbit().get_orbit_track`) |
| `tatc.schemas.Instrument`, `PointedInstrument`, `ConicalInstrument`, `Point`, and `Instrument.compute_footprint_center` | Point-coverage scenarios and ground-track instrument scenes | Access results, point markers, per-point timelines, footprint/scan-center lines, and Inputs summary |

### Used on the server, not yet displayed in the Study pane

| TATC 3.6.0 public API | Server compute today | Current output and viewer gap |
| --- | --- | --- |
| `tatc.analysis.collect_multi_observations`, `aggregate_observations`, `reduce_observations` | Legacy regional cell-center studies (`begin_access_run`, `set_access_region`, `finish_access_run` in `src/coverage/generic_coverage.py`) | Returned via `get_access_daily`, `get_access_cells` (GeoJSON), and `get_access_revisit`; regional cells and heatmaps are not yet drawn in the Study pane |
| `tatc.analysis.collect_observations` (with `ConicalInstrument`, `PointedInstrument`, `Attitude`, `NadirReference`, `VelocityFrame`) | Regional conical, pointed, and mixed access studies (`finish_conical_study`, `finish_pointed_study`, `finish_mixed_study` via `src/instruments/conical_tatc.py` and `src/instruments/pointed_tatc.py`) | Returned via paged event, daily, cell GeoJSON, revisit, event-spacing, and `export_study` JSON tools; not yet drawn in the Study pane |

## Accepted by the point-coverage layer with partial viewer or editor exposure

These inputs are validated, computed, and preserved for Study pane reruns, but not every field is editable in the Inputs panel or shown as a separate Cesium layer.

| Input | Server compute | Model-visible summary | Editable in Inputs | Shown in Cesium |
| --- | --- | --- | --- | --- |
| `PointedInstrument` (`roll_angle`, `pitch_angle`, cross/along-track FOV, `is_rectangular`) | Yes; keeps viewing epochs when the footprint contains the point; continuous metrics unavailable | Yes | Yes, except `is_rectangular` and pixel fields | Yes; sampled footprint and boresight/center line |
| `ConicalInstrument` (`cone_angle`, `along_track_field_of_view`, `scan_center_azimuth`, `scan_half_width`) | Yes; keeps valid cone crossings; continuous metrics unavailable | Yes | Yes; `field_of_regard` shown only when supplied | Yes; instantaneous scan footprints preserving sectors, holes, and antimeridian splits, plus optional sampled trail |
| Instrument constraints (`req_self_sunlit`, `req_target_sunlit`, `min_access_time`, `access_time_fixed`) | Yes | Yes | Yes, except `access_time_fixed` | No day/night context |
| Non-circular orbits (`sso`, `keplerian`, `molniya`, `tundra`, `geosynchronous`) | Yes; orbit JSON is listed | Yes | No ("Orbital elements are preserved") | Yes, as tracks |
| Circular RAAN and true anomaly | Yes | Yes | No; only altitude and inclination | Yes |
| `compute_ground_track` dissolved geometry | Yes, with explicit instrument | Instrument name, sample step, and limits | Window, step interval, and dissolve toggle; geometry settings preserved | Yes, in the Study pane |

Tool descriptions for point studies mention only circular, OMM, and TLE orbits. An invalid orbit returns TAT-C's full multi-model validation error (16 entries for an incomplete Molniya orbit), which is hard for a chat model to act on.

## Backlog: TATC capabilities not yet exposed by the MCP layer

Each item below is a potential future server tool or Study pane layer (chosen in Inputs, computed by TAT-C on the server, drawn in Cesium, and summarized in text for chat). This backlog reflects the original TAT-C 3.5.1 review updated to TAT-C 3.6.0 public export paths; newer TAT-C 3.6.0 additions (such as radar tracks, region observations, limb sampling, feature/space sampling, and coincidence analysis under `tatc.analysis`) have not yet been scoped or reviewed for MCP exposure.

### Instrument geometry

| TATC 3.6.0 public API | Computes | Potential Cesium visualization | Potential pane control |
| --- | --- | --- | --- |
| `tatc.utils.compute_projected_ray_position` | Ground intersection of any ray | Satellite-to-corner frustum lines | Part of the Footprints layer |
| `tatc.analysis.collect_ground_pixels` | Ground position of each detector pixel (rectangular `PointedInstrument`) | Pixel grid showing sampling and overlap | Pixel counts, oversampling |
| `tatc.utils.compute_limb` | Outline of the Earth disk visible from the satellite | Horizon circle following the satellite | Visible-Earth layer |

### Orbits and constellations

| TATC 3.6.0 public API | Computes | Potential Cesium visualization | Potential pane control |
| --- | --- | --- | --- |
| `tatc.schemas.WalkerConstellation` (delta/star) | Satellites from planes, count, and relative spacing | All members and orbital planes, colored by plane | Constellation builder in Inputs |
| `tatc.schemas.TrainConstellation` | Satellites in sequence at an interval, optional repeat ground track | Train members along one track | Interval, count |
| `tatc.schemas.SOCConstellation` | Streets-of-coverage arrangement from swath width and packing distance | Planes and adjacent swaths | Swath width, packing |
| `tatc.schemas.MOGConstellation` | Mutual orbiting group around a reference orbit | Relative motion of the group | Axes, direction, count |
| `tatc.analysis.collect_orbit_track` (`ECEF`, `ECI`, position/velocity via `OrbitCoordinate`, `OrbitOutput`) | Non-WGS84 state vectors and velocities (WGS84 positions are already used in `generate_ground_track` / `ground_track_map`) | Earth-fixed or inertial orbit display; velocity vectors | Reference-frame toggle |

Constellation schemas are currently rejected in point-coverage scenarios (`type: Input should be 'satellite'`) because scenarios accept only `Satellite` objects.

### Area coverage generation and gridding

| TATC 3.6.0 public API | Computes | Potential Cesium visualization | Potential pane control |
| --- | --- | --- | --- |
| `tatc.generation.generate_points_fibonacci_lattice`, `generate_points_uniform_spacing`, `generate_points_uniform_angular_distance` (optional mask) | Study points over a region or globe | Generated point sets over a polygon or the globe | Region, spacing, method |
| `tatc.generation.generate_cells_uniform_spacing`, `generate_cells_uniform_angular_spacing` | Grid cells over a region | Cell outlines | Grid size |
| `tatc.analysis.grid_observations` | Per-cell samples, mean access, and harmonic-mean revisit | Area coverage and revisit heatmaps | Metric, color scale |

### Ground stations and latency

| TATC 3.6.0 public API | Computes | Potential Cesium visualization | Potential pane control |
| --- | --- | --- | --- |
| `tatc.schemas.GroundStation` (`min_elevation_angle`, `min_access_time`) | Station definition | Station markers and visibility cones | Add stations, minimum elevation |
| `tatc.analysis.collect_downlinks` | Contact windows between satellites and stations | Satellite-station links; contacts on the timeline | Station filter |
| `tatc.analysis.compute_latencies`, `reduce_latencies` | Delay from observation to first downlink, per point | Latency timeline and table | Metric |
| `tatc.analysis.grid_latencies` | Per-cell latency statistics | Latency heatmap | Grid, metric |

### Navigation and radio occultation

| TATC 3.6.0 public API | Computes | Potential Cesium visualization | Potential pane control |
| --- | --- | --- | --- |
| `tatc.analysis.compute_dop` (`GDOP`, `PDOP`, `HDOP`, `VDOP`, `TDOP`) | Dilution of precision over time at a point | Lines to visible satellites; DOP time series | Method, minimum elevation |
| `tatc.analysis.collect_ro_observations` | Radio-occultation events and tangent-point tracks | Tangent-point profiles in 3D | Receiver and transmitter sets, elevation range |

### Illumination

| TATC 3.6.0 public API | Computes | Potential Cesium visualization | Potential pane control |
| --- | --- | --- | --- |
| Solar columns from `tatc.analysis.collect_observations(..., omit_solar=False)` (`sat_sunlit`, solar altitude/azimuth) | Sunlit state and solar angles per observation | Observations marked day or night; Cesium sun lighting and terminator | Lighting toggle; illumination constraint |

TAT-C does not produce a solar-illumination mask as a separate product.

## Unsupported capabilities in the MCP instructions

Point-coverage views draw sampled footprints and optional sampled footprint trails for supplied basic, pointed, and conical instruments, but do not render dissolved swaths (use `ground_track_map` or `visualize(view="ground_track")` with an explicit instrument for dissolved sampled footprint areas). Solar-illumination masks, observation scheduling/tasking, downlink/latency, cost models, and design-space optimization remain unsupported. Regional coverage uses the staged `begin`/`region`/`finish` workflow (legacy, conical, pointed, or mixed), whose GeoJSON cells are not yet drawn in the Study pane. Area heatmaps and downlink latency are TAT-C capabilities not yet exposed in the Study pane rather than TAT-C limitations; observation scheduling, cost models, and design-space optimization are outside TAT-C itself.
