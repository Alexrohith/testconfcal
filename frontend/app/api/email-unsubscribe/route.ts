const API_BASE_URL = (
  process.env.NEXT_PUBLIC_API_URL ?? "http://127.0.0.1:8000"
).replace(/\/+$/, "");
const MAX_UNSUBSCRIBE_REQUEST_BYTES = 2048;

function response(
  body: string,
  status: number,
  contentType = "application/json",
): Response {
  return new Response(body, {
    status,
    headers: {
      "Cache-Control": "no-store",
      "Content-Type": contentType,
      "Referrer-Policy": "no-referrer",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

export async function POST(request: Request): Promise<Response> {
  const body = await readBoundedBody(request);
  if (body === null) {
    return response('{"status":"expired_or_invalid"}', 200);
  }

  const target = new URL("/api/email-unsubscribe", `${API_BASE_URL}/`);
  target.search = new URL(request.url).search;
  try {
    const upstream = await fetch(target, {
      method: "POST",
      cache: "no-store",
      redirect: "manual",
      headers: {
        "Content-Type": request.headers.get("content-type") ?? "application/json",
      },
      body,
    });
    return response(
      await upstream.text(),
      upstream.status,
      upstream.headers.get("content-type") ?? "application/json",
    );
  } catch {
    return response(
      '{"detail":"Email unsubscribe is temporarily unavailable."}',
      503,
    );
  }
}

async function readBoundedBody(request: Request): Promise<ArrayBuffer | null> {
  const reader = request.body?.getReader();
  if (!reader) return new ArrayBuffer(0);

  const chunks: Uint8Array[] = [];
  let byteLength = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    byteLength += value.byteLength;
    if (byteLength > MAX_UNSUBSCRIBE_REQUEST_BYTES) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }

  const buffer = new ArrayBuffer(byteLength);
  const boundedBody = new Uint8Array(buffer);
  let offset = 0;
  for (const chunk of chunks) {
    boundedBody.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return buffer;
}
