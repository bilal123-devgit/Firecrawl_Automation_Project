// // import { z } from "zod";
// import { config } from "../../../../config";
// import { EngineScrapeResult } from "..";
// import { Meta } from "../..";
// // import { robustFetch } from "../../lib/fetch";
// // import { getInnerJson } from "@mendable/firecrawl-rs";

// // TEMPORARY: the local Playwright service is disabled. Every URL that reaches
// // this engine is sent straight to Scrape.do and the returned HTML is used.
// // The original Playwright implementation is kept, commented out, below.
// //
// // Scrape.do API mode, same parameters as the Python helper
// // (geoCode pk, render, domcontentloaded, customWait, super).
// export async function scrapeURLWithPlaywright(
//   meta: Meta,
// ): Promise<EngineScrapeResult> {
//   if (!config.SCRAPEDO_TOKEN) {
//     throw new Error(
//       "SCRAPEDO_TOKEN is not set. Add it to .env and recreate the api containers.",
//     );
//   }

//   const targetUrl = meta.rewrittenUrl ?? meta.url;
//   const protocol = new URL(targetUrl).protocol;
//   if (protocol !== "http:" && protocol !== "https:") {
//     throw new Error(`Unsupported protocol "${protocol}"`);
//   }

//   const requestedWait = meta.options.waitFor ?? 0;
//   const params = new URLSearchParams({
//     token: config.SCRAPEDO_TOKEN,
//     url: targetUrl,
//     geoCode: "pk",
//     render: "true",
//     waitUntil: "domcontentloaded",
//     customWait: String(
//       requestedWait > 0 ? Math.min(requestedWait, 35000) : 5000,
//     ),
//     super: "true",
//   });

//   const apiUrl = config.SCRAPEDO_URL || "https://api.scrape.do/";
//   // The token is in the query string, so never log or rethrow this URL.
//   const res = await fetch(`${apiUrl}?${params.toString()}`, {
//     method: "GET",
//     signal: meta.abort.asSignal(),
//   });
//   const html = await res.text();
//   const contentType = res.headers.get("content-type") ?? undefined;

//   meta.logger.info("Scrape.do responded", {
//     status: res.status,
//     length: html.length,
//   });

//   return {
//     url: targetUrl,
//     html,
//     statusCode: res.status,
//     contentType,
//     proxyUsed: "basic",
//   };
// }

// export function playwrightMaxReasonableTime(meta: Meta): number {
//   return (meta.options.waitFor ?? 0) + 90000;
// }



import { readFile, stat } from "node:fs/promises";
import { z } from "zod";
import { config } from "../../../../config";
import { EngineScrapeResult } from "..";
import { Meta } from "../..";
// import { robustFetch } from "../../lib/fetch";
// import { getInnerJson } from "@mendable/firecrawl-rs";

// TEMPORARY: the local Playwright service is disabled. The URL's hostname
// picks a proxy provider from proxy-routes.json, which returns the HTML.

const PROVIDERS = ["decodo", "zenrows", "scrapydo", "crawlbase"] as const;
type Provider = (typeof PROVIDERS)[number];
type Params = Record<string, unknown>;

const GroupSchema = z.record(z.string(), z.record(z.string(), z.unknown()));
const RoutesSchema = z.object({
  decodo_configs: GroupSchema.default({}),
  zenrows_configs: GroupSchema.default({}),
  scrapydo_configs: GroupSchema.default({}),
  fallback: z.enum(PROVIDERS).default("crawlbase"),
});
type Routes = z.infer<typeof RoutesSchema>;

// Checked in this order. Inside a group, the first keyword found in the
// hostname wins (same rule as the Python: keyword in hostname).
const GROUPS = [
  { provider: "decodo", key: "decodo_configs" },
  { provider: "zenrows", key: "zenrows_configs" },
  { provider: "scrapydo", key: "scrapydo_configs" },
] as const;

// Defaults for HTML scraping; a site's own params override them.
const DEFAULTS: Record<Provider, Params> = {
  decodo: { headless: "html", locale: "en-us" },
  zenrows: { js_render: "true", premium_proxy: "true", proxy_country: "us" },
  scrapydo: {
    render: "true",
    super: "true",
    geoCode: "pk",
    waitUntil: "domcontentloaded",
    customWait: "5000",
  },
  crawlbase: {},
};

let cache: { mtimeMs: number; routes: Routes } | null = null;

// Re-read whenever the file changes, so edits need no rebuild.
async function loadRoutes(): Promise<Routes> {
  const path = config.PROXY_ROUTES_FILE || "/app/proxy-routes.json";
  let mtimeMs: number;
  try {
    mtimeMs = (await stat(path)).mtimeMs;
  } catch {
    throw new Error(`Proxy routes file not found at ${path}`);
  }
  if (cache && cache.mtimeMs === mtimeMs) return cache.routes;
  const routes = RoutesSchema.parse(JSON.parse(await readFile(path, "utf8")));
  cache = { mtimeMs, routes };
  return routes;
}

function need(value: string | undefined, name: string): string {
  if (!value) throw new Error(`${name} is not set in .env`);
  return value;
}

type Fetched = { html: string; statusCode: number; contentType?: string };

// Error messages never include the request URL: it carries the API key.
async function callProvider(
  provider: Provider,
  targetUrl: string,
  params: Record<string, string>,
  signal: AbortSignal,
): Promise<Fetched> {
  if (provider === "decodo") {
    const auth = need(config.DECODO_AUTH, "DECODO_AUTH");
    const res = await fetch("https://scraper-api.decodo.com/v2/scrape", {
      method: "POST",
      headers: {
        accept: "application/json",
        "content-type": "application/json",
        authorization: auth.startsWith("Basic ") ? auth : `Basic ${auth}`,
      },
      body: JSON.stringify({ ...params, url: targetUrl }),
      signal,
    });
    const first = (await res.json().catch(() => null))?.results?.[0];
    if (typeof first?.content !== "string") {
      throw new Error(`Decodo returned no content (HTTP ${res.status})`);
    }
    return {
      html: first.content,
      statusCode:
        typeof first.status_code === "number" ? first.status_code : res.status,
      contentType: "text/html",
    };
  }

  let endpoint: string;
  if (provider === "scrapydo") {
    const q = new URLSearchParams({
      ...params,
      token: need(config.SCRAPEDO_TOKEN, "SCRAPEDO_TOKEN"),
      url: targetUrl,
    });
    endpoint = `${config.SCRAPEDO_URL || "https://api.scrape.do/"}?${q.toString()}`;
  } else if (provider === "zenrows") {
    const q = new URLSearchParams({
      ...params,
      apikey: need(config.ZENROWS_API_KEY, "ZENROWS_API_KEY"),
      url: targetUrl,
    });
    endpoint = `https://api.zenrows.com/v1/?${q.toString()}`;
  } else {
    // A JavaScript token renders JS pages; the normal token does not.
    const q = new URLSearchParams({
      ...params,
      token: need(
        config.CRAWLBASE_JS_TOKEN || config.CRAWLBASE_TOKEN,
        "CRAWLBASE_TOKEN",
      ),
      url: targetUrl,
    });
    endpoint = `https://api.crawlbase.com/?${q.toString()}`;
  }

  const res = await fetch(endpoint, { signal });
  const original = Number(res.headers.get("original_status"));
  return {
    html: await res.text(),
    statusCode:
      provider === "crawlbase" && original > 0 ? original : res.status,
    contentType: res.headers.get("content-type") ?? undefined,
  };
}

async function routeAndFetch(meta: Meta): Promise<EngineScrapeResult> {
  const targetUrl = meta.rewrittenUrl ?? meta.url;
  const parsed = new URL(targetUrl);
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    throw new Error(`Unsupported protocol "${parsed.protocol}"`);
  }

  const routes = await loadRoutes();

  let provider: Provider = routes.fallback;
  let siteParams: Params = {};
  let matchedKeyword: string | null = null;
  search: for (const group of GROUPS) {
    for (const [keyword, p] of Object.entries(routes[group.key])) {
      if (parsed.hostname.includes(keyword.toLowerCase())) {
        provider = group.provider;
        siteParams = p;
        matchedKeyword = keyword;
        break search;
      }
    }
  }

  const merged: Params = { ...DEFAULTS[provider], ...siteParams };
  // Screenshot settings can stay in the file; they are dropped for HTML.
  for (const key of Object.keys(merged)) {
    if (/^(screenshot.*|returnjson)$/i.test(key)) delete merged[key];
  }
  const waitFor = meta.options.waitFor ?? 0;
  if (waitFor > 0 && provider === "scrapydo") {
    merged.customWait = Math.min(waitFor, 35000);
  }
  if (waitFor > 0 && provider === "zenrows") {
    merged.wait = Math.min(waitFor, 30000);
  }

  const params: Record<string, string> = {};
  for (const [key, value] of Object.entries(merged)) {
    if (value === undefined || value === null) continue;
    params[key] =
      typeof value === "object" ? JSON.stringify(value) : String(value);
  }

  meta.logger.info(
    `Proxy router selected provider ${provider} for ${parsed.hostname} (keyword: ${matchedKeyword ?? "fallback"})`,
    {
      host: parsed.hostname,
      provider,
      matchedKeyword,
    },
  );

  const result = await callProvider(
    provider,
    targetUrl,
    params,
    meta.abort.asSignal(),
  );

  meta.logger.info(
    `Proxy provider ${provider} responded: status ${result.statusCode}, ${result.html.length} chars`,
    {
      provider,
      status: result.statusCode,
      length: result.html.length,
    },
  );

  return {
    url: targetUrl,
    html: result.html,
    statusCode: result.statusCode,
    contentType: result.contentType,
    proxyUsed: "basic",
  };
}

// A failed or unconfigured provider must not fall through to Firecrawl's plain
// fetch engine, which would reach the site with no proxy. The problem is
// reported as a 502 result instead, so the scrape ends here with a clear
// message in data.metadata.error.
export async function scrapeURLWithPlaywright(
  meta: Meta,
): Promise<EngineScrapeResult> {
  try {
    return await routeAndFetch(meta);
  } catch (error) {
    // Timeouts and cancellations must keep propagating.
    if (meta.abort.asSignal().aborted) throw error;
    const message =
      error instanceof Error ? error.message : "Proxy router failed";
    meta.logger.warn("Proxy router failed", { message });
    return {
      url: meta.rewrittenUrl ?? meta.url,
      html: "",
      statusCode: 502,
      error: `Proxy router: ${message}`,
      proxyUsed: "basic",
    };
  }
}

export function playwrightMaxReasonableTime(meta: Meta): number {
  return (meta.options.waitFor ?? 0) + 90000;
}



/* ---------------------------------------------------------------------------
   ORIGINAL PLAYWRIGHT IMPLEMENTATION (disabled). To restore: delete the
   Scrape.do function above, uncomment this block and the three imports at the
   top, and restore playwrightMaxReasonableTime to waitFor + 30000.

export async function scrapeURLWithPlaywright(
  meta: Meta,
): Promise<EngineScrapeResult> {
  const response = await robustFetch({
    url: config.PLAYWRIGHT_MICROSERVICE_URL!,
    headers: {
      "Content-Type": "application/json",
    },
    body: {
      url: meta.rewrittenUrl ?? meta.url,
      wait_after_load: meta.options.waitFor,
      timeout: meta.abort.scrapeTimeout(),
      headers: meta.options.headers,
      skip_tls_verification: meta.options.skipTlsVerification,
    },
    method: "POST",
    logger: meta.logger.child("scrapeURLWithPlaywright/robustFetch"),
    schema: z.object({
      content: z.string(),
      pageStatusCode: z.number(),
      pageError: z.string().optional(),
      contentType: z.string().optional(),
      // Optional: older playwright-service builds don't send it.
      url: z.string().optional(),
    }),
    mock: meta.mock,
    abort: meta.abort.asSignal(),
  });

  if (response.contentType?.includes("application/json")) {
    response.content = await getInnerJson(response.content);
  }

  return {
    // The landed URL reported by the service. Redirect threat and blocklist
    // re-checks compare it against the requested URL. Falls back to the
    // requested URL for older services or a non-http(s) value (about:blank).
    url: landedHttpUrl(response.url) ?? meta.rewrittenUrl ?? meta.url,
    html: response.content,
    statusCode: response.pageStatusCode,
    error: response.pageError,
    contentType: response.contentType,

    proxyUsed: "basic",
  };
}

function landedHttpUrl(url: string | undefined): string | undefined {
  if (!url) return undefined;
  try {
    const { protocol } = new URL(url);
    return protocol === "http:" || protocol === "https:" ? url : undefined;
  } catch {
    return undefined;
  }
}

export function playwrightMaxReasonableTime(meta: Meta): number {
  return (meta.options.waitFor ?? 0) + 30000;
}
--------------------------------------------------------------------------- */
