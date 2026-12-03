/**
 * SSE 流式聊天客户端。
 *
 * 由于 EventSource 只支持 GET，而聊天接口需要 POST 发送消息体，
 * 这里使用 fetch + ReadableStream 手动解析 text/event-stream。
 *
 * 回调：
 *   onToken(content)         — 收到流式文本 token
 *   onToolCall({name, arguments, call_id})
 *   onToolResult({name, result, truncated})
 *   onDone({session_id})     — 流结束
 *   onError(message)         — 出错
 *   signal                   — AbortSignal，可用于中断
 */

// 后端 SSE 在 120s 无事件时发 error 并结束；前端必须有自己的兜底，
// 否则后端进程被 kill、网络半开这类情况下，界面会永远转圈（没有任何报错）。
const IDLE_TIMEOUT_MS = 130_000 // 比后端 120s 兜底多 10s，让后端的错误先说话
const TOTAL_TIMEOUT_MS = 300_000 // 单轮总上限，防止慢速持续吐字把页面钉死

export async function streamChat({ message, sessionId, onToken, onToolCall, onToolResult, onDone, onError, signal }) {
  const ctrl = new AbortController()
  let abortedByUser = false
  if (signal) {
    if (signal.aborted) return
    signal.addEventListener('abort', () => { abortedByUser = true; ctrl.abort() }, { once: true })
  }
  const totalTimer = setTimeout(() => ctrl.abort(), TOTAL_TIMEOUT_MS)

  try {
    const res = await fetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, session_id: sessionId || null }),
      signal: ctrl.signal,
    })

    if (!res.ok) {
      let detail = res.statusText
      try {
        const err = await res.json()
        detail = err.detail || err.message || detail
      } catch {
        // ignore
      }
      throw new Error(detail)
    }

    const reader = res.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    while (true) {
      // 空闲看门狗：await reader.read() 会一直挂着，服务端失联时不会抛错
      let idleTimer
      const idle = new Promise((_, reject) => {
        idleTimer = setTimeout(() => reject(new Error('__idle__')), IDLE_TIMEOUT_MS)
      })
      let chunk
      try {
        chunk = await Promise.race([reader.read(), idle])
      } finally {
        clearTimeout(idleTimer)
      }
      const { done, value } = chunk
      if (done) break

      buffer += decoder.decode(value, { stream: true })
      // SSE 事件以 \n\n 分隔
      const parts = buffer.split('\n\n')
      buffer = parts.pop() || ''

      for (const part of parts) {
        if (!part.trim()) continue
        const lines = part.split('\n')
        let event = 'message'
        let data = ''
        for (const line of lines) {
          if (line.startsWith('event: ')) event = line.slice(7)
          else if (line.startsWith('data: ')) data += line.slice(6)
        }
        if (!data) continue
        let payload = {}
        try {
          payload = JSON.parse(data)
        } catch {
          payload = { raw: data }
        }

        switch (event) {
          case 'token':
            onToken?.(payload.content || '')
            break
          case 'tool_call':
            onToolCall?.(payload)
            break
          case 'tool_result':
            onToolResult?.(payload)
            break
          case 'done':
            onDone?.(payload)
            break
          case 'error':
            onError?.(payload.message || '未知错误')
            break
        }
      }
    }
  } catch (err) {
    if (err?.message === '__idle__') {
      onError?.(`服务端 ${Math.round(IDLE_TIMEOUT_MS / 1000)} 秒无响应，请检查后端是否仍在运行`)
      return
    }
    if (abortedByUser || err.name === 'AbortError') {
      // 总时长超限也会走到这里：此时用户并没有点停止
      if (!abortedByUser) onError?.(`单轮对话超过 ${Math.round(TOTAL_TIMEOUT_MS / 1000)} 秒已中断`)
      return
    }
    onError?.(err.message || '网络错误')
  } finally {
    clearTimeout(totalTimer)
  }
}
