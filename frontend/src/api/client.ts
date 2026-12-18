// A small fetch wrapper that makes auth invisible to the rest of the app:
//
//   request  -> attach "Authorization: Bearer <token>" if we have one
//   response -> normalize FastAPI errors to Error(message); on a 401 from a
//               protected route, drop the session and send the user to /login
//
// Components and hooks never touch tokens — they just call api.get/post/...
// (This replaced axios: the same behaviour in ~60 lines instead of ~14 kB
// gzipped in the bundle every visitor downloads first.)

export const TOKEN_KEY = 'onetrip.token'
export const USER_KEY = 'onetrip.user'

function parse(text: string): unknown {
  if (!text) return undefined
  try {
    return JSON.parse(text)
  } catch {
    return text
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {}
  const token = localStorage.getItem(TOKEN_KEY) // read fresh — never a stale closure
  if (token) headers.Authorization = `Bearer ${token}`

  // No blanket Content-Type: fetch sets form-encoding for URLSearchParams (the
  // OAuth2 login) and multipart for FormData. Forcing JSON there makes login 422.
  let payload: BodyInit | undefined
  if (body instanceof URLSearchParams || body instanceof FormData) {
    payload = body
  } else if (body !== undefined) {
    headers['Content-Type'] = 'application/json'
    payload = JSON.stringify(body)
  }

  let response: Response
  try {
    response = await fetch(path, { method, headers, body: payload })
  } catch {
    throw new Error('Network error: is the server running?')
  }
  const data = parse(await response.text())
  if (response.ok) return data as T

  // Session expired / revoked on a protected route -> clean logout.
  // (401s from /api/auth/* are normal "wrong password" responses — those
  // must reach the login form, not trigger a redirect loop.)
  if (response.status === 401 && !path.includes('/api/auth/') && localStorage.getItem(TOKEN_KEY)) {
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(USER_KEY)
    if (!window.location.pathname.startsWith('/login')) {
      window.location.assign('/login')
    }
  }

  // FastAPI errors: {"detail": "message"} or {"detail": [{msg: ...}, ...]}
  const detail = (data as { detail?: unknown } | undefined)?.detail
  let message = `Request failed with status code ${response.status}`
  if (typeof detail === 'string') message = detail
  else if (Array.isArray(detail) && detail[0]?.msg) message = String(detail[0].msg)
  throw new Error(message)
}

export const api = {
  get: <T>(path: string) => request<T>('GET', path),
  post: <T>(path: string, body?: unknown) => request<T>('POST', path, body),
  patch: <T>(path: string, body?: unknown) => request<T>('PATCH', path, body),
  del: (path: string) => request<void>('DELETE', path).then(() => undefined),
}
