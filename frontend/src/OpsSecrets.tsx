import { useCallback, useEffect, useMemo, useState } from 'react'
import { deleteSecret, loadSecrets, lockSecrets, secretsState, unlockSecrets } from './api'
import { Glass } from './OpsOverview'
import type { SecretFile, SecretHost, SecretProject, Secrets } from './types'

// The secrets tab of /ops: every host's nginx configs, .env files and certbot renewal settings, for a move to a new
// server. Agents seal them for the hub; a password of its own (not the Cloudflare login) opens them for 10 minutes.
// Nothing goes away by itself: a silent host or a file gone from the server stays, marked, until a person deletes it.
// The token and the files live in this module only: no storage, no URL, gone on reload or when the time is up.
// Keys: / filters (the page's filter), j/k move between projects, h/l fold and unfold the host.

type Session = { token: string; expiresAt: number; data: Secrets }
type Pick = { h: SecretHost; p: SecretProject }
let session: Session | null = null

const SILENT_AFTER_S = 30 * 60
const valid = () => (session && session.expiresAt * 1000 > Date.now() ? session : null)
const remember = (s: Session | null) => {
  session = s
  return s
}
const quote = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`
const SYMLINK = /^# symlink -> (.+)\n$/
const day = (iso?: string | null) => (iso ? iso.slice(5, 16).replace('T', ' ') : '—')
const keyOf = (h: SecretHost, p: SecretProject) => `${h.host}|${p.path}`

function ago(unix?: number | null, now = Date.now()): string {
  if (!unix) return 'never'
  const s = Math.max(0, now / 1000 - unix)
  return s < 90 ? 'just now' : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 172800 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} d ago`
}

function copyText(text: string): Promise<void> {
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text)
  // plain http (the dev VM): the old way still works
  const area = document.createElement('textarea')
  area.value = text
  area.style.position = 'fixed'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.select()
  document.execCommand('copy')
  area.remove()
  return Promise.resolve()
}

// one paste on the new server puts every file back where it was, .env files readable by their owner only
function restoreScript(host: string, p: SecretProject, files: SecretFile[]): string {
  const lines = [`# ${host} · ${p.name} · ${p.path}`]
  for (const f of files) {
    const target = `${p.path.replace(/\/$/, '')}/${f.path}`
    lines.push(`mkdir -p ${quote(target.slice(0, target.lastIndexOf('/')))}`)
    const link = SYMLINK.exec(f.text)
    if (link) {
      lines.push(`ln -sfn ${quote(link[1])} ${quote(target)}`)
      continue
    }
    lines.push(`cat > ${quote(target)} <<'DAEDALUS_EOF'`, f.text.replace(/\n$/, ''), 'DAEDALUS_EOF')
    if (/(^|\/)\.env|\.env$/.test(f.path)) lines.push(`chmod 600 ${quote(target)}`)
  }
  return `${lines.join('\n')}\n`
}

// ------------------------------------------------------------------ small parts ---

function CopyButton({ text, label = 'copy' }: { text: string; label?: string }) {
  const [done, setDone] = useState(false)
  return (
    <button
      type="button"
      onClick={() =>
        copyText(text).then(() => {
          setDone(true)
          window.setTimeout(() => setDone(false), 1500)
        })
      }
      className={`shrink-0 rounded-full px-3 py-0.5 text-xs transition ${done ? 'bg-good/20 text-good' : 'bg-white/10 text-white/70 hover:bg-white/20 hover:text-white'}`}
    >
      {done ? 'copied' : label}
    </button>
  )
}

// two steps: the first click asks, the second deletes; anything else (Esc, 4 s) takes it back
function DeleteButton({ what, onDelete }: { what: string; onDelete: () => Promise<void> }) {
  const [asking, setAsking] = useState(false)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    if (!asking) return
    const timer = window.setTimeout(() => setAsking(false), 4000)
    return () => window.clearTimeout(timer)
  }, [asking])
  if (!asking)
    return (
      <button type="button" onClick={() => setAsking(true)} className="shrink-0 rounded-full px-2.5 py-0.5 text-xs text-white/40 transition hover:bg-bad/15 hover:text-bad">
        delete
      </button>
    )
  return (
    <span className="flex shrink-0 items-center gap-1 text-xs">
      <span className="text-bad">delete {what}?</span>
      <button
        type="button"
        disabled={busy}
        onClick={() => {
          setBusy(true)
          onDelete().finally(() => setBusy(false))
        }}
        className="rounded-full bg-bad/25 px-2.5 py-0.5 text-bad hover:bg-bad/35"
      >
        {busy ? '…' : 'yes'}
      </button>
      <button type="button" onClick={() => setAsking(false)} className="rounded-full bg-white/10 px-2.5 py-0.5 text-white/70 hover:bg-white/20">
        no
      </button>
    </span>
  )
}

function Gone({ since }: { since?: string | null }) {
  if (!since) return null
  return <span className="shrink-0 rounded-full bg-warn/15 px-2 py-px text-[11px] text-warn">gone since {day(since)}</span>
}

function LockIcon({ open = false }: { open?: boolean }) {
  return (
    <svg viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round">
      <rect x="4.5" y="10.5" width="15" height="10" rx="2.5" />
      <path d={open ? 'M8 10.5V7.5a4 4 0 0 1 7.6-1.7' : 'M8 10.5V7.5a4 4 0 0 1 8 0v3'} />
    </svg>
  )
}

function Chevron({ open }: { open: boolean }) {
  return (
    <svg viewBox="0 0 16 16" className={`h-3.5 w-3.5 shrink-0 transition-transform ${open ? 'rotate-90' : ''}`} fill="none" stroke="currentColor" strokeWidth={2}>
      <path d="M6 4l4 4-4 4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

// ------------------------------------------------------------------------- door ---

function Door({ onOpen }: { onOpen: (s: Session) => void }) {
  const [configured, setConfigured] = useState<boolean | null>(null)
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    secretsState()
      .then((s) => setConfigured(s.configured))
      .catch(() => setConfigured(false))
  }, [])
  const submit = async () => {
    setBusy(true)
    setError(null)
    try {
      const { token, expiresAt } = await unlockSecrets(password)
      setPassword('')
      onOpen({ token, expiresAt, data: await loadSecrets(token) })
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="flex h-full items-start justify-center pt-[8vh]">
      <Glass title="secrets" right="sealed on every agent" className="w-full max-w-md">
        <div className="flex items-center gap-3 text-white/80">
          <span className="flex h-10 w-10 items-center justify-center rounded-2xl bg-white/10 text-white">
            <LockIcon />
          </span>
          <p className="text-sm leading-snug text-white/60">
            nginx configs, <span className="font-mono text-white/80">.env</span> files and certbot renewal settings of every host, for a move.
            Opens for 10 minutes.
          </p>
        </div>
        {configured === false ? (
          <p className="mt-4 text-sm text-warn">not set up on this hub: SECRETS_VAULT is empty. See docs/FLEET.md, “Файлы проектов для переезда”.</p>
        ) : (
          <form
            className="mt-4 flex gap-2"
            onSubmit={(e) => {
              e.preventDefault()
              if (password && !busy) void submit()
            }}
          >
            <input
              type="password"
              autoFocus
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              onKeyDown={(e) => e.stopPropagation()}
              placeholder="secrets password"
              className="glass-pill min-w-0 flex-1 px-4 py-1.5 text-sm outline-none placeholder:text-white/35"
            />
            <button type="submit" disabled={!password || busy} className="rounded-full bg-good/20 px-4 py-1.5 text-sm text-good disabled:opacity-40">
              {busy ? 'opening…' : 'open'}
            </button>
          </form>
        )}
        {error && <p className="mt-2 text-sm text-bad">{error}</p>}
      </Glass>
    </div>
  )
}

function Countdown({ until, onLock }: { until: number; onLock: () => void }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const left = Math.max(0, Math.round(until - now / 1000))
  return (
    <span className="flex items-center gap-2">
      <span className={`tabular-nums ${left < 60 ? 'text-warn' : 'text-white/45'}`}>
        locks in {Math.floor(left / 60)}:{String(left % 60).padStart(2, '0')}
      </span>
      <button type="button" onClick={onLock} className="flex items-center gap-1 rounded-full bg-white/10 px-2.5 py-0.5 text-white/70 hover:bg-white/20 hover:text-white">
        <LockIcon open /> lock
      </button>
    </span>
  )
}

// ---------------------------------------------------------------------- the tab ---

function hostTone(h: SecretHost, now: number): { dot: string; word: string } {
  if (!h.watched) return { dot: 'bg-white/25', word: `not in the fleet · last heard ${ago(h.lastContact, now)}` }
  if (!h.lastContact || now / 1000 - h.lastContact > SILENT_AFTER_S) return { dot: 'bg-warn', word: `agent silent · last heard ${ago(h.lastContact, now)}` }
  return { dot: 'bg-good', word: `heard ${ago(h.lastContact, now)}` }
}

// what the filter keeps: a project whose host, name or path matches shows every file; otherwise only matching files
function visible(hosts: SecretHost[], needle: string): { h: SecretHost; projects: { p: SecretProject; files: SecretFile[] }[] }[] {
  const n = needle.trim().toLowerCase()
  const hit = (...s: (string | null | undefined)[]) => !n || s.some((x) => x?.toLowerCase().includes(n))
  return hosts
    .map((h) => ({
      h,
      projects: h.projects
        .map((p) => ({ p, files: hit(h.host, p.name, p.path) ? p.files : p.files.filter((f) => hit(f.path)) }))
        .filter(({ p, files }) => hit(h.host, p.name, p.path) || files.length > 0),
    }))
    .filter(({ h, projects }) => projects.length > 0 || hit(h.host))
}

export function OpsSecrets({ search = '' }: { search?: string }) {
  const [current, setCurrent] = useState<Session | null>(valid)
  const [picked, setPicked] = useState<string | null>(null)
  const [folded, setFolded] = useState<Set<string>>(new Set())
  const [error, setError] = useState<string | null>(null)
  const [now, setNow] = useState(() => Date.now())

  const lock = useCallback(() => {
    if (session) void lockSecrets(session.token).catch(() => undefined)
    setCurrent(remember(null))
  }, [])

  useEffect(() => {
    if (!current) return
    const timer = window.setTimeout(lock, Math.max(0, current.expiresAt * 1000 - Date.now()))
    const ticker = window.setInterval(() => setNow(Date.now()), 30_000)
    return () => {
      window.clearTimeout(timer)
      window.clearInterval(ticker)
    }
  }, [current, lock])

  const tree = useMemo(() => visible(current?.data.hosts ?? [], search), [current, search])
  const flat: Pick[] = useMemo(
    () => tree.flatMap(({ h, projects }) => (folded.has(h.host) && !search ? [] : projects.map(({ p }) => ({ h, p })))),
    [tree, folded, search],
  )
  const chosen = flat.find(({ h, p }) => keyOf(h, p) === picked) ?? flat[0]
  const shownFiles = chosen ? (tree.find((t) => t.h.host === chosen.h.host)?.projects.find((x) => x.p.path === chosen.p.path)?.files ?? []) : []

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.target instanceof HTMLSelectElement || !chosen) return
      const index = flat.findIndex(({ h, p }) => keyOf(h, p) === keyOf(chosen.h, chosen.p))
      if (e.key === 'j' || e.key === 'ArrowDown' || e.key === 'k' || e.key === 'ArrowUp') {
        e.preventDefault()
        const next = flat[Math.max(0, Math.min(flat.length - 1, index + (e.key === 'j' || e.key === 'ArrowDown' ? 1 : -1)))]
        if (next) setPicked(keyOf(next.h, next.p))
      } else if (e.key === 'h' || e.key === 'l') {
        setFolded((f) => {
          const out = new Set(f)
          if (e.key === 'h') out.add(chosen.h.host)
          else out.delete(chosen.h.host)
          return out
        })
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [flat, chosen])

  if (!current)
    return (
      <Door
        onOpen={(s) => setCurrent(remember(s))}
      />
    )

  const remove = async (entry: { host: string; project?: string; file?: string }) => {
    try {
      await deleteSecret(current.token, entry)
      const data = await loadSecrets(current.token)
      setCurrent(remember({ ...current, data }))
      setError(null)
    } catch (e) {
      if ((e as { status?: number }).status === 401) lock()
      else setError((e as Error).message)
    }
  }

  const total = current.data.hosts.reduce((n, h) => n + h.projects.reduce((m, p) => m + p.files.length, 0), 0)
  const gone = current.data.hosts.reduce((n, h) => n + h.projects.reduce((m, p) => m + (p.goneAt ? p.files.length : p.files.filter((f) => f.goneAt).length), 0), 0)

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[minmax(0,24rem)_minmax(0,1fr)]">
      <Glass title={`secrets · ${current.data.hosts.length} hosts · ${total} files`} right={<Countdown until={current.expiresAt} onLock={lock} />} className="flex min-h-0 flex-col">
        <p className="-mt-1 mb-2 text-[11px] text-white/35">
          {search ? `filter “${search}” · Esc clears` : '/ filter by host, project or file · j/k move · h/l fold'}
          {gone > 0 && <span className="text-warn"> · {gone} no longer on their server</span>}
        </p>
        {error && <p className="mb-2 text-xs text-bad">{error}</p>}
        <div className="scrollbar-thin -mx-2 min-h-0 flex-1 space-y-2 overflow-auto px-2">
          {tree.length === 0 && <p className="px-1 text-sm text-white/40">{search ? 'nothing matches' : 'no agent has sent anything yet'}</p>}
          {tree.map(({ h, projects }) => {
            const open = !folded.has(h.host) || !!search
            const tone = hostTone(h, now)
            return (
              <div key={h.host} className="rounded-2xl bg-white/[0.03]">
                <div className="flex items-center gap-2 px-2 py-1.5">
                  <button
                    type="button"
                    onClick={() =>
                      setFolded((f) => {
                        const out = new Set(f)
                        if (out.has(h.host)) out.delete(h.host)
                        else out.add(h.host)
                        return out
                      })
                    }
                    className="flex min-w-0 flex-1 items-center gap-2 text-left"
                  >
                    <Chevron open={open} />
                    <span className={`h-2 w-2 shrink-0 rounded-full ${tone.dot}`} />
                    <span className="truncate text-sm font-semibold text-white/90">{h.host}</span>
                    <span className="shrink-0 text-xs tabular-nums text-white/35">{h.projects.length}</span>
                  </button>
                  <DeleteButton what="host" onDelete={() => remove({ host: h.host })} />
                </div>
                {open && (
                  <div className="pb-1.5">
                    <p className="px-3 pb-1 pl-9 text-[11px] text-white/35">
                      {tone.word}
                      {h.changedAt && ` · files changed ${day(h.changedAt)}`}
                    </p>
                    {h.error && <p className="px-3 pl-9 text-xs text-warn">{h.error}</p>}
                    {projects.map(({ p, files }) => {
                      const active = chosen && keyOf(chosen.h, chosen.p) === keyOf(h, p)
                      return (
                        <button
                          key={p.path}
                          type="button"
                          onClick={() => setPicked(keyOf(h, p))}
                          className={`mx-1 flex w-[calc(100%-0.5rem)] items-center gap-2 rounded-xl px-2 py-1.5 pl-8 text-left text-sm transition ${active ? 'bg-white/[0.12] text-white' : 'text-white/70 hover:bg-white/[0.06]'}`}
                        >
                          <span className={`h-1.5 w-1.5 shrink-0 rounded-full ${p.goneAt ? 'bg-warn' : p.note ? 'bg-white/25' : 'bg-good'}`} />
                          <span className="min-w-0 flex-1 truncate">{p.name}</span>
                          {p.goneAt && <span className="shrink-0 text-[11px] text-warn">gone</span>}
                          <span className="shrink-0 text-xs tabular-nums text-white/40">{p.note && !files.length ? 'not visible' : files.length}</span>
                        </button>
                      )
                    })}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      </Glass>

      <Glass
        title={chosen ? `${chosen.h.host} · ${chosen.p.name}` : 'project'}
        right={
          chosen && (
            <span className="flex items-center gap-2">
              {shownFiles.length > 0 && <CopyButton text={restoreScript(chosen.h.host, chosen.p, shownFiles)} label="copy restore script" />}
              <DeleteButton what="project" onDelete={() => remove({ host: chosen.h.host, project: chosen.p.path })} />
            </span>
          )
        }
        className="flex min-h-0 flex-col"
      >
        {chosen && (
          <div className="-mt-2 mb-3 flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs text-white/40">{chosen.p.path}</span>
            <Gone since={chosen.p.goneAt} />
          </div>
        )}
        {chosen?.p.goneAt && <p className="mb-2 text-xs text-white/45">no longer on {chosen.h.host}: kept here until you delete it</p>}
        {chosen?.p.note && <p className="mb-2 text-sm text-warn">{chosen.p.note}</p>}
        {chosen && !chosen.p.note && shownFiles.length === 0 && <p className="text-sm text-white/40">no nginx, .env or certbot files in this folder</p>}
        {!chosen && <p className="text-sm text-white/40">pick a project on the left</p>}
        <div className="scrollbar-thin -mx-2 min-h-0 flex-1 space-y-3 overflow-auto px-2 pb-2">
          {chosen &&
            shownFiles.map((f) => (
              <div key={f.path} className={`rounded-2xl border bg-black/25 ${f.goneAt ? 'border-warn/25' : 'border-white/10'}`}>
                <div className="flex flex-wrap items-center gap-2 border-b border-white/5 px-3 py-1.5">
                  <span className="min-w-0 flex-1 truncate font-mono text-xs text-white/85">{f.path}</span>
                  <Gone since={f.goneAt} />
                  <span className="shrink-0 text-[11px] text-white/35">since {day(f.since)}</span>
                  <CopyButton text={f.text} />
                  <DeleteButton what="file" onDelete={() => remove({ host: chosen.h.host, project: chosen.p.path, file: f.path })} />
                </div>
                <pre className="scrollbar-thin max-h-80 overflow-auto whitespace-pre-wrap break-all px-3 py-2 font-mono text-xs leading-snug text-white/70">{f.text}</pre>
              </div>
            ))}
        </div>
      </Glass>
    </div>
  )
}
