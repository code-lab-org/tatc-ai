# Documentation

## Start and operate

- Run a mixed-instrument study in LibreChat and export the results. [Chat quickstart](quickstart-chat.md)
- Connect an MCP client directly to the standalone server. [MCP quickstart](quickstart-mcp.md)
- Choose and configure a model provider. [Model providers](providers.md)
- Set up or maintain a hosted stack. [Deployment](deployment.md)

## Use tools and interpret results

- Look up tool inputs, outputs, and study workflows. [MCP tools](tools.md)
- Open the Study pane, use the map, and rerun a study. [Coverage explorer](coverage-explorer.md)
- Interpret access, coverage, and revisit results. [Methods and limitations](methods-and-limitations.md)

## Test and develop

- Run model evals and understand the scoped CI gate. [Tool-calling evaluation](evaluation.md)
- Understand cache expiry, cooldowns, and recovery. [CelesTrak cache](celestrak-cache-design.md)
- Check what the server computes and what the Study pane displays. [Visualization capabilities and gaps](tatc-visualization-gaps.md)

## Background designs and notebooks

- Read the original research on public catalogs, mission documents, and parser behavior. [Instrument data sources](instrument-data-sources.md)
- Read the original design for mixed-instrument geometric access. [Mixed-instrument specification](mixed-instrument-spec.md)
- Read the original snow study prompt. The notebook contains prose. [Snow study brief](snow_study.ipynb)
- Explore standalone TAT-C examples. They require Jupyter, TAT-C, Matplotlib, and Cartopy. The examples have yet to be verified on the current server dependencies. [General TAT-C examples](general_examples.ipynb)
