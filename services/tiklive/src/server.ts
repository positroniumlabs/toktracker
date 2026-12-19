import http from "node:http";
import { createHmac, timingSafeEqual } from "node:crypto";
import { URL } from "node:url";
import * as Effect from "effect/Effect";
import * as Fiber from "effect/Fiber";
import * as Layer from "effect/Layer";
import * as Socket from "effect/socket/Socket";
import * as Stream from "effect/Stream";
import { LiveConnection, TikTokWeb } from "tiklive/core";
import { WebSocket, WebSocketServer } from "ws";

const PORT = Number.parseInt(process.env.TIKLIVE_PORT || "8090", 10);
const HOST = process.env.TIKLIVE_HOST || "0.0.0.0";

// F-12: HMAC-Shared-Secret-Auth für /ws. Ohne Secret werden ALLE /ws-
// Upgrades abgelehnt (fail-closed) – /health bleibt für Healthchecks offen.
const SHARED_SECRET = (process.env.TIKLIVE_SHARED_SECRET || "").trim();
// Replay-Fenster für signierte Requests (Sekunden).
const AUTH_TOLERANCE_SECONDS = Number.parseInt(
  process.env.TIKLIVE_AUTH_TOLERANCE_SECONDS || "30",
  10,
);
// Verbindliche Connection-Limits (F-12): global pro Bridge und pro Client
// (Client-Kennung via x-tiklive-client-id Header).
const MAX_CONNECTIONS = Number.parseInt(process.env.TIKLIVE_MAX_CONNECTIONS || "128", 10);
const MAX_CONNECTIONS_PER_CLIENT = Number.parseInt(
  process.env.TIKLIVE_MAX_CONNECTIONS_PER_CLIENT || "64",
  10,
);

function mergeCookieHeaders(baseCookie: string, sessionCookie: string): string {
  const extras = sessionCookie
    .split(";")
    .map((part) => part.trim())
    .filter((part) => part.length > 0 && !/^ttwid=/i.test(part));
  if (extras.length === 0) return baseCookie;
  return baseCookie ? `${baseCookie}; ${extras.join("; ")}` : extras.join("; ");
}

function buildConnectionLayer(cookieHeader?: string | null) {
  const cleanCookie = cookieHeader?.trim();
  if (!cleanCookie) {
    return LiveConnection.layer();
  }
  const wsLayer = Layer.succeed(Socket.WebSocketConstructor)((url, wsOptions) => {
    const clientOpts =
      wsOptions && typeof wsOptions === "object" && !Array.isArray(wsOptions)
        ? (wsOptions as Socket.WebSocketClientOptions)
        : undefined;
    const baseHeaders = clientOpts?.headers ?? {};
    const existingCookie =
      typeof baseHeaders.Cookie === "string"
        ? baseHeaders.Cookie
        : typeof baseHeaders.cookie === "string"
          ? baseHeaders.cookie
          : "";
    const mergedCookie = mergeCookieHeaders(existingCookie, cleanCookie);
    const mergedOptions: Socket.WebSocketClientOptions = {
      ...clientOpts,
      headers: {
        ...baseHeaders,
        Cookie: mergedCookie,
      },
    };
    return new globalThis.WebSocket(
      url,
      mergedOptions as unknown as string | string[],
    ) as unknown as Socket.WebSocketLike;
  });
  return Layer.mergeAll(TikTokWeb.layer(), wsLayer);
}

function classifyError(err: unknown): { code: string; message: string } {
  if (err && typeof err === "object") {
    const record = err as Record<string, unknown>;
    const tag = typeof record._tag === "string" ? record._tag : undefined;
    const name = typeof record.name === "string" ? record.name : undefined;
    const message =
      typeof record.message === "string"
        ? record.message
        : err instanceof Error
          ? err.message
          : JSON.stringify(err);
    return {
      code: tag || name || "ConnectError",
      message,
    };
  }
  return {
    code: "ConnectError",
    message: typeof err === "string" ? err : String(err),
  };
}

function sendJson(ws: WebSocket, payload: unknown): void {
  if (ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(payload));
  }
}

/**
 * F-12: Prüft die HMAC-Signatur eines /ws-Upgrades.
 * Signiert wird "<timestamp>\n<METHOD>\n<path><query>" exakt wie auf der
 * Leitung – der Python-Client (services/ingest/tiklive_client.py) baut
 * denselben String. Der Zeitstempel begrenzt die Gültigkeit (Replay-Fenster).
 */
function verifyBridgeSignature(req: http.IncomingMessage, parsed: URL): boolean {
  if (!SHARED_SECRET) return false;
  const timestamp = req.headers["x-tiklive-timestamp"];
  const signature = req.headers["x-tiklive-signature"];
  if (typeof timestamp !== "string" || typeof signature !== "string") return false;
  if (!/^\d+$/.test(timestamp) || !/^[0-9a-fA-F]{64}$/.test(signature)) return false;
  const ts = Number.parseInt(timestamp, 10);
  const now = Math.floor(Date.now() / 1000);
  if (Math.abs(now - ts) > AUTH_TOLERANCE_SECONDS) return false;
  const payload = `${timestamp}\n${req.method ?? "GET"}\n${parsed.pathname}${parsed.search}`;
  const expected = createHmac("sha256", SHARED_SECRET).update(payload, "utf8").digest("hex");
  const provided = Buffer.from(signature.toLowerCase(), "utf8");
  const expectedBuf = Buffer.from(expected, "utf8");
  return provided.length === expectedBuf.length && timingSafeEqual(provided, expectedBuf);
}

function rejectUpgrade(socket: import("node:stream").Duplex, status: string, message: string): void {
  socket.write(`HTTP/1.1 ${status}\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n${message}`);
  socket.destroy();
}

const activeFibers = new Set<Fiber.Fiber<void, never>>();
// F-12: Verbindliche Connection-Limits (global + pro Client).
let activeConnections = 0;
const clientConnections = new Map<string, number>();

const server = http.createServer((req, res) => {
  if (req.url === "/health") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        ok: true,
        service: "tiklive-bridge",
        activeStreams: activeFibers.size,
        activeConnections,
        maxConnections: MAX_CONNECTIONS,
        maxConnectionsPerClient: MAX_CONNECTIONS_PER_CLIENT,
        authConfigured: SHARED_SECRET.length > 0,
      }),
    );
    return;
  }
  res.writeHead(404, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ error: "Not found" }));
});

const wss = new WebSocketServer({ noServer: true });

server.on("upgrade", (req, socket, head) => {
  const parsed = new URL(req.url || "/", `http://${req.headers.host || "localhost"}`);
  if (parsed.pathname !== "/ws") {
    socket.write("HTTP/1.1 404 Not Found\r\n\r\n");
    socket.destroy();
    return;
  }
  // F-12: Cookies niemals als Query-Parameter akzeptieren (landeten sonst in
  // Proxy-/Container-Logs). Der einzige Cookie-Pfad ist der x-tiktok-cookie
  // Header.
  if (parsed.searchParams.has("cookie")) {
    console.warn(
      "[tiklive-bridge] Abgelehnter /ws-Request mit cookie-Query-Parameter – "
        + "Cookies gehören ausschließlich in den x-tiktok-cookie Header (F-12).",
    );
    rejectUpgrade(socket, "400 Bad Request", "cookie query parameter is not allowed; use the x-tiktok-cookie header");
    return;
  }
  // F-12: Shared-Secret/HMAC-Auth erzwingen (fail-closed ohne Secret).
  if (!verifyBridgeSignature(req, parsed)) {
    if (!SHARED_SECRET) {
      console.error(
        "[tiklive-bridge] TIKLIVE_SHARED_SECRET ist nicht gesetzt – /ws-Upgrade abgelehnt (fail-closed, F-12).",
      );
    } else {
      console.warn("[tiklive-bridge] /ws-Upgrade mit ungültiger/fehlender HMAC-Signatur abgelehnt.");
    }
    rejectUpgrade(socket, "401 Unauthorized", "invalid or missing bridge signature");
    return;
  }
  // F-12: Verbindliche Limits – global und pro Client.
  const rawClientId = req.headers["x-tiklive-client-id"];
  const clientId =
    typeof rawClientId === "string" && rawClientId.trim().length > 0
      ? rawClientId.trim()
      : "anonymous";
  if (activeConnections >= MAX_CONNECTIONS) {
    console.warn(`[tiklive-bridge] Globales Connection-Limit erreicht (${MAX_CONNECTIONS}) – Upgrade abgelehnt.`);
    rejectUpgrade(socket, "503 Service Unavailable", "bridge connection limit reached");
    return;
  }
  const perClient = clientConnections.get(clientId) ?? 0;
  if (perClient >= MAX_CONNECTIONS_PER_CLIENT) {
    console.warn(
      `[tiklive-bridge] Per-Client-Connection-Limit für ${clientId} erreicht (${MAX_CONNECTIONS_PER_CLIENT}) – Upgrade abgelehnt.`,
    );
    rejectUpgrade(socket, "429 Too Many Requests", "per-client connection limit reached");
    return;
  }
  activeConnections += 1;
  clientConnections.set(clientId, perClient + 1);
  (req as http.IncomingMessage & { tikliveClientId?: string }).tikliveClientId = clientId;
  wss.handleUpgrade(req, socket, head, (ws) => {
    wss.emit("connection", ws, req, parsed);
  });
});

wss.on("connection", (ws: WebSocket, req: http.IncomingMessage, parsed: URL) => {
  const clientId =
    (req as http.IncomingMessage & { tikliveClientId?: string }).tikliveClientId ?? "anonymous";
  // F-12: Zähler pro Verbindung genau einmal freigeben (close/error können
  // beide feuern).
  let connectionReleased = false;
  const releaseConnection = (): void => {
    if (connectionReleased) return;
    connectionReleased = true;
    activeConnections = Math.max(0, activeConnections - 1);
    const current = clientConnections.get(clientId) ?? 0;
    if (current <= 1) {
      clientConnections.delete(clientId);
    } else {
      clientConnections.set(clientId, current - 1);
    }
  };

  const rawHandle = (parsed.searchParams.get("handle") || "").trim().replace(/^@+/, "");
  const roomId = (parsed.searchParams.get("roomId") || "").trim() || undefined;
  const includeHistory = parsed.searchParams.get("includeHistory") === "1";
  // F-12: Cookie ausschließlich aus dem Header – der Query-Parameter-Pfad
  // wurde entfernt (Upgrade wird bereits mit 400 abgelehnt).
  const cookieHeader =
    typeof req.headers["x-tiktok-cookie"] === "string" ? req.headers["x-tiktok-cookie"] : "";

  if (!rawHandle) {
    sendJson(ws, { type: "error", code: "InvalidRequest", message: "Missing handle parameter" });
    ws.close(1008, "Missing handle");
    return;
  }

  let closed = false;
  let endedWithError = false;

  const stream = LiveConnection.connect(rawHandle, {
    roomId,
    reconnect: false,
    includeHistory,
  }).pipe(
    Stream.tap((evt) =>
      Effect.sync(() => {
        if (closed) return;
        if (evt._tag === "Connected") {
          sendJson(ws, {
            type: "connected",
            roomId: evt.roomId || roomId || "",
            wsHost: evt.wsHost || "",
            room: evt.room ?? null,
          });
        } else if (evt._tag === "Event") {
          sendJson(ws, {
            type: "event",
            event: evt.event,
          });
        } else if (evt._tag === "Disconnected") {
          sendJson(ws, {
            type: "disconnected",
            reason: evt.reason,
            willReconnect: evt.willReconnect,
            detail: evt.detail ?? null,
          });
        }
      }),
    ),
    Stream.runDrain,
    Effect.catch((err: unknown) =>
      Effect.sync(() => {
        if (closed) return;
        endedWithError = true;
        const { code, message } = classifyError(err);
        sendJson(ws, { type: "error", code, message });
      }),
    ),
    Effect.ensuring(
      Effect.sync(() => {
        activeFibers.delete(fiber);
        if (!closed) {
          closed = true;
          if (!endedWithError && ws.readyState === WebSocket.OPEN) {
            ws.close(1000, "Stream ended");
          } else if (ws.readyState === WebSocket.OPEN) {
            ws.close(1011, "Stream error");
          }
        }
      }),
    ),
    Effect.provide(buildConnectionLayer(cookieHeader)),
  );

  const fiber = Effect.runFork(stream);
  activeFibers.add(fiber);

  ws.on("close", () => {
    releaseConnection();
    if (closed) return;
    closed = true;
    void Effect.runPromise(Fiber.interrupt(fiber)).catch(() => undefined);
  });

  ws.on("error", () => {
    releaseConnection();
    if (closed) return;
    closed = true;
    void Effect.runPromise(Fiber.interrupt(fiber)).catch(() => undefined);
  });
});

function shutdown(signal: string): void {
  console.log(`[tiklive-bridge] Received ${signal}, shutting down...`);
  for (const fiber of activeFibers) {
    void Effect.runPromise(Fiber.interrupt(fiber)).catch(() => undefined);
  }
  wss.close();
  server.close(() => process.exit(0));
  setTimeout(() => process.exit(0), 3000).unref();
}

process.on("SIGINT", () => shutdown("SIGINT"));
process.on("SIGTERM", () => shutdown("SIGTERM"));

server.listen(PORT, HOST, () => {
  console.log(`[tiklive-bridge] Listening on http://${HOST}:${PORT}`);
  if (!SHARED_SECRET) {
    console.error(
      "[tiklive-bridge] WARNUNG: TIKLIVE_SHARED_SECRET ist nicht gesetzt – alle /ws-Verbindungen "
        + "werden abgelehnt (fail-closed, F-12). /health bleibt erreichbar.",
    );
  }
  console.log(
    `[tiklive-bridge] Limits: max ${MAX_CONNECTIONS} Verbindungen global, `
      + `max ${MAX_CONNECTIONS_PER_CLIENT} pro Client, Auth-Toleranz ${AUTH_TOLERANCE_SECONDS}s.`,
  );
});
