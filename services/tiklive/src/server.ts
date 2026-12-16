import http from "node:http";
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

const activeFibers = new Set<Fiber.Fiber<void, never>>();

const server = http.createServer((req, res) => {
  if (req.url === "/health") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        ok: true,
        service: "tiklive-bridge",
        activeStreams: activeFibers.size,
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
  wss.handleUpgrade(req, socket, head, (ws) => {
    wss.emit("connection", ws, req, parsed);
  });
});

wss.on("connection", (ws: WebSocket, req: http.IncomingMessage, parsed: URL) => {
  const rawHandle = (parsed.searchParams.get("handle") || "").trim().replace(/^@+/, "");
  const roomId = (parsed.searchParams.get("roomId") || "").trim() || undefined;
  const includeHistory = parsed.searchParams.get("includeHistory") === "1";
  const cookieHeader =
    (typeof req.headers["x-tiktok-cookie"] === "string" ? req.headers["x-tiktok-cookie"] : "") ||
    (parsed.searchParams.get("cookie") || "");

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
    if (closed) return;
    closed = true;
    void Effect.runPromise(Fiber.interrupt(fiber)).catch(() => undefined);
  });

  ws.on("error", () => {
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
});
