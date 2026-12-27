export type ReadResponse = { requestId: string; url: string; status: number | undefined; length: number }

type Received = {
  requestId: string
  response: { url: string; status: number; headers: Record<string, string> }
}

export function navigationResponse(prefix: string, accept: (response: ReadResponse) => void, refuse: () => void) {
  let pending: ReadResponse | undefined

  function received({ requestId, response }: Received) {
    if (!response.url.startsWith(prefix)) return
    if (pending) {
      refuse()
      return
    }
    const length = Number(Object.entries(response.headers).find(([name]) => name.toLowerCase() === 'content-length')?.[1])
    pending = { requestId, url: response.url, status: response.status, length }
  }

  function finished({ requestId }: { requestId: string }) {
    if (pending?.requestId !== requestId) return
    accept(pending)
    pending = undefined
  }

  return { received, finished }
}
