# Deploy Kehuzx as a private Compose project on zimupc

Kehuzx will run as an independent Docker Compose project under `C:\Deploy\kehuzx`, connected to Zimu through a private Docker network. Its MCP endpoint will not be exposed directly to the public network, and its user interface will be reached through the existing Zimu Nginx entrypoint so that the service can be upgraded and rolled back independently without creating an unauthenticated side door.

