Here is the whole path, from your keyboard to the final JSON.

## 0. The big picture: three places
```
 [1] YOUR PC                  [2] DOCKER (on your PC)                    [3] THE INTERNET
 -----------                  ------------------------------------      ----------------
 main.py  ---- HTTP ---->     api container (Firecrawl)  ---- HTTPS ---> proxy provider
 (Python)    localhost:3002      |   router, cleaning, LLM step           (Scrape.do / ZenRows / Decodo)
                                 |                                            |
                                 |  <------------ HTML --------------------- |  fetches the target site
                                 |
                                 +---- HTTPS ----> OpenRouter -> LLM model
```
Firecrawl is a program that lives inside a Docker container. Your Python script talks to it over HTTP, like a website.

## 1. Docker in plain words
- **Image:** a packed copy of the program. The api image is built from `apps/api` and contains only the compiled code in `/app/dist`, not your `.ts` source files.
- **Container:** a running copy of an image. The api container is where Firecrawl runs.
- **docker-compose.yaml** ([file](docker-compose.yaml)): starts several containers together and joins them on a private network called `backend`.
  - **`api`:** Firecrawl. Its start command is `node dist/src/harness.js --start-docker`.
  - **`playwright-service`:** the old browser service. It still runs, but nothing calls it now.
  - **`redis`, `rabbitmq`, `nuq-postgres`:** support services for queues and limits. A single `/v2/scrape` runs inside the api process, so they mostly matter for queued jobs like crawls.
- **Ports:** the line `"3002:3002"` connects port 3002 on your PC to port 3002 inside the api container. That is why `localhost:3002` reaches Firecrawl.
- **Environment:** `docker-compose.yaml` copies values from `.env` into the container's environment (model name, API keys, and so on).
- **Volume:** `./proxy-routes.json:/app/proxy-routes.json:ro` shows your site list file inside the container, read-only.

Rebuild and recreate rules:
- You change `.env`: `docker compose up -d --force-recreate api`.
- You change `.ts` code: `docker compose up -d --build api`.
- You change `proxy-routes.json`: the router checks the file's modified time, so it should pick up the change without a restart.

## 2. The request, step by step

**Step 1. `main.py` builds the request.** It makes one JSON body: the URL, `proxy: "basic"`, and `formats` with `markdown` and `json` (your prompt and schema).

**Step 2. It enters Docker.** `main.py` sends `POST http://localhost:3002/v2/scrape`. Docker Desktop forwards the traffic to the api container on port 3002.

**Step 3. Firecrawl receives it.** The harness process starts the API server and the workers. The server routes `/v2/scrape` to [controllers/v2/scrape.ts](apps/api/src/controllers/v2/scrape.ts). Self-hosted mode has `USE_DB_AUTHENTICATION=false`, so no API key is needed. The request is checked against the schema in [controllers/v2/types.ts](apps/api/src/controllers/v2/types.ts). The controller then runs the scrape job inside the API process.

**Step 4. The scrape job picks an engine.** [scrapeURL/index.ts](apps/api/src/scraper/scrapeURL/index.ts) works through a list of engines in order, defined in [engines/index.ts](apps/api/src/scraper/scrapeURL/engines/index.ts). It checks each result: a normal 2xx page with text counts as success. Some 401, 403 and 429 answers can trigger a stealth-proxy retry when `proxy` is `auto`, which is why you use `basic`.

**Step 5. The proxy router fetches the page.** The "playwright" engine slot is now your router, [engines/playwright/index.ts](apps/api/src/scraper/scrapeURL/engines/playwright/index.ts):
1. It reads the hostname of the URL.
2. It reads `proxy-routes.json` and looks for the first keyword that appears in the hostname, checking Decodo, then ZenRows, then Scrape.do. No match means the `fallback` (Scrape.do).
3. It builds the request with that provider's default settings plus that site's settings, and your `waitFor` if you set one.
4. It calls the provider from the container over HTTPS, using the keys in the environment (`config.ts` reads them).
5. The provider loads the real website and returns the HTML.
6. It logs "Proxy router selected provider ..." and "Proxy provider ... responded ...".
7. If anything fails, for example a missing key or a provider error, it returns a clear 502 error and does not fetch the site directly without a proxy.

**Step 6. The HTML is cleaned.** Firecrawl's normal steps strip scripts and unwanted elements, then convert the HTML into Markdown.

**Step 7. The model step.** Only now does the LLM get involved. [transformers/llmExtract.ts](apps/api/src/scraper/scrapeURL/transformers/llmExtract.ts):
1. It trims the Markdown if it's longer than 80% of the model's input limit, and adds a warning.
2. It builds the message: Firecrawl's sentence ("Transform the following content into structured JSON... this user request: *your prompt* ...") plus the page Markdown. Your schema is sent as the structured-output schema.
3. [lib/generic-ai.ts](apps/api/src/lib/generic-ai.ts) picks the model: `MODEL_NAME` from `.env` replaces Firecrawl's default.
4. It calls OpenRouter with your key and the `OPENAI_BASE_URL`.
5. OpenRouter runs the chosen model and returns the JSON. Firecrawl reads the exact token counts and costs internally, but it doesn't send them back to you.

**Step 8. The response comes back.** The API sends `{ success, data: { markdown, json, metadata, warning } }` to your script.

**Step 9. `main.py` finishes.** It computes the quality checks, estimates tokens and cost, reads the container log to find the provider that was used, prints the report, and adds the run to `results.json` and `results.csv`.

## 3. How a value reaches the code
```
.env  ->  docker-compose.yaml (environment:)  ->  container environment  ->  config.ts  ->  the code
```
If a key is missing from any link in that chain, the code sees nothing. For example, `SCRAPEDO_TOKEN` was missing from `.env` in your first error.

## 4. Where things fail, and what you'd see
- **Docker not running:** `main.py` says it can't connect, or the connection is refused.
- **Container just restarted:** "connection closed unexpectedly". Wait about 30 seconds.
- **Site not in `proxy-routes.json`:** it goes to the fallback provider.
- **Provider key missing or rejected:** a 502 with "Proxy router: ... is not set in .env" or a provider error.
- **Page too big for the model:** a `data.warning` that the input was trimmed.
- **Wrong model name:** a "Not Found" warning from OpenRouter.

## 5. What is stock Firecrawl and what is yours
- **Yours:** the router, `proxy-routes.json`, the new settings in `config.ts` and `docker-compose.yaml`, the keys in `.env`, and the `model-test` folder.
- **Stock:** everything else.

I haven't run anything for this answer. I wrote it from the files and code we read earlier. The parts about Redis, RabbitMQ and Postgres are the ones I'm least sure of, since I only saw them in `docker-compose.yaml`. If you want, I can turn this into the browser diagram again.