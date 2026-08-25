# Deploy Kehuzx as a private Compose project on zimupc

Kehuzx will run as an independent Docker Compose project under `C:\Deploy\kehuzx`, connected to Zimu through a private Docker network. Its MCP endpoint will not be exposed directly to the public network, and its user interface will be reached through the existing Zimu Nginx entrypoint so that the service can be upgraded and rolled back independently without creating an unauthenticated side door.

The Zimu customer-followup Agent must use a deployment-provided `MCP_FOLLOWUP_READ_TOKEN`.
That identity is restricted at both MCP discovery and call time to the five approved follow-up
read tools; it must be distinct from the general read token and the deterministic write token.
