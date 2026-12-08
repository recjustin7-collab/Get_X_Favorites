# Get_X_Favorites

A self-hosted, single-user knowledge base for your X bookmarks. It uses the official X API and DeepSeek to turn bookmarks into searchable summaries, keywords and topics. The interface and generated summaries are primarily in Chinese.

1. Download or clone the repository. From the directory containing `compose.yaml`, run `docker compose up -d --build` (Docker Engine 28+ and Docker Compose).
2. Open `http://127.0.0.1:8088`. Set up your own DeepSeek API key, X Client ID and X Client Secret. There is no keyless demo.
3. Register the exact callback `http://127.0.0.1:8088/oauth/x/callback` in your X application, then complete X OAuth in the browser.
4. X sync starts paused. Unpause it in the Updates menu only when ready to read bookmarks. X and DeepSeek may charge for usage.

Weekly review builds topics from your bookmarks rather than predefined categories. It skips unchanged content when no items are pending. You can disable scheduled review separately and inspect the actual prompts and reported token usage.

Keep the app on loopback: this version has no separate access password. For a NAS, use an SSH local tunnel rather than exposing the port. Bookmark excerpts are sent to DeepSeek for analysis. See the [Chinese README](../README.md) for the full setup, privacy details, troubleshooting and known limitations. Source code: [MIT](../LICENSE).
