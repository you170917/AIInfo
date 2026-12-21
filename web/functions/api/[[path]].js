// Pages Function：把同源 /api/* 请求代理到 API Worker（对外只暴露 pages.dev 域名，前端无需跨域）
// 上游 Worker 地址可用环境变量 API_ORIGIN 覆盖
const DEFAULT_API_ORIGIN = "https://ai-daily-api.ai-daily-you170917.workers.dev";

export async function onRequest(context) {
  const { request, env } = context;
  const url = new URL(request.url);
  const origin = (env && env.API_ORIGIN) || DEFAULT_API_ORIGIN;
  const target = origin.replace(/\/+$/, "") + url.pathname + url.search;

  const headers = new Headers(request.headers);
  headers.delete("host");

  let body = undefined;
  if (request.method !== "GET" && request.method !== "HEAD") {
    body = await request.arrayBuffer();
  }
  const upstream = await fetch(target, {
    method: request.method,
    headers,
    body,
    redirect: "manual",
  });
  const respHeaders = new Headers(upstream.headers);
  respHeaders.delete("set-cookie");
  return new Response(upstream.body, { status: upstream.status, headers: respHeaders });
}
