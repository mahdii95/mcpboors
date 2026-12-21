# tse-mcp

Tehran Stock Exchange data for Claude, served from a home Linux server.

Three read-only MCP servers behind a small HTTP bridge and a Cloudflare quick tunnel, so Claude can use
them as custom connectors from any device:

| Path | Server | What it gives |
|---|---|---|
| `/<token>/tse` | **TSE Technical** (this repo, `tse_technical.py`) | Adjusted price history, indicators, support/resistance, real/legal money flow, index history, intraday candles |
| `/<token>/tsetmc` | [tsetmc-mcp](https://github.com/sepehr071/tsetmc-mcp) 0.2.3 | Live quotes, order book, market movers, indices |
| `/<token>/codal` | [codal-mcp](https://github.com/sepehr071/codal-mcp) 0.2.6 | Codal disclosures and financial statements |

## Install (Ubuntu, server with an Iranian internet connection)

```bash
curl -fsSL https://raw.githubusercontent.com/mahdii95/mcpboors/main/install.sh | sudo bash
```

The script installs `uv` and `cloudflared` (from GitHub releases), copies the bridge to `/opt/tse-mcp`,
creates two systemd services (`tse-mcp`, `tse-tunnel`), runs a self-test and prints the connector URLs.
Run `tse-urls` later to see the current addresses (a quick tunnel gets a new address when it restarts).

## Security

- The bridge listens on `127.0.0.1:8787` only; it is reachable from outside only through the tunnel.
- Every URL carries a random 48-character token generated **on the server** (`/opt/tse-mcp/token`);
  nothing secret is stored in this repository. Keep the connector URLs private.
- All three servers are read-only: they send GET requests to TSETMC and Codal and never trade.
- To rotate the token: `sudo rm /opt/tse-mcp/token` and run the installer again.

## Files

- `install.sh` — installer
- `bridge.py` — stdio → Streamable HTTP bridge for MCP servers (Python standard library only)
- `tse_technical.py` — TSE Technical MCP server (Python standard library only)

tsetmc-mcp and codal-mcp are third-party projects by Sepehr Radmard under the PolyForm Noncommercial
license; this repository does not include their code, the installer fetches them from PyPI.
Not financial advice.
