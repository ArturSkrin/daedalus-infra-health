import { useEffect, useState } from 'react'
import { loadSecrets, lockSecrets, secretsState, unlockSecrets } from './api'
import { Glass } from './OpsOverview'
import type { SecretHost, SecretProject, Secrets } from './types'

// The secrets tab of /ops: every host's nginx configs, .env files and certbot renewal settings, for a move to a new
// server. Agents seal them for the hub; a password of its own (not the Cloudflare login) opens them for 10 minutes.
// The token and the files live in this module only: no storage, no URL, gone on reload or when the time is up.

type Session = { token: string; expiresAt: number; data: Secrets }
let session: Session | null = null

const valid = () => (session && session.expiresAt * 1000 > Date.now() ? session : null)
const quote = (s: string) => `'${s.replace(/'/g, `'\\''`)}'`
const SYMLINK = /^# symlink -> (.+)\n$/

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
function restoreScript(host: string, p: SecretProject): string {
  const lines = [`# ${host} · ${p.name} · ${p.path}`]
  for (const [rel, text] of Object.entries(p.files)) {
    const target = `${p.path.replace(/\/$/, '')}/${rel}`
    const dir = target.slice(0, target.lastIndexOf('/'))
    lines.push(`mkdir -p ${quote(dir)}`)
    const link = SYMLINK.exec(text)
    if (link) {
      lines.push(`ln -sfn ${quote(link[1])} ${quote(target)}`)
      continue
    }
    lines.push(`cat > ${quote(target)} <<'DAEDALUS_EOF'`, text.replace(/\n$/, ''), 'DAEDALUS_EOF')
    if (/(^|\/)\.env|\.env$/.test(rel)) lines.push(`chmod 600 ${quote(target)}`)
  }
  return `${lines.join('\n')}\n`
}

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

function LockIcon({ open = false }: { open?: boolean }) {
  return (
    <svg viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round">
      <rect x="4.5" y="10.5" width="15" height="10" rx="2.5" />
      <path d={open ? 'M8 10.5V7.5a4 4 0 0 1 7.6-1.7' : 'M8 10.5V7.5a4 4 0 0 1 8 0v3'} />
    </svg>
  )
}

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
          <p className="mt-4 text-sm text-warn">
            not set up on this hub: SECRETS_VAULT is empty. See docs/FLEET.md, “Project files”.
          </p>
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
        <LockIcon open /> lock now
      </button>
    </span>
  )
}

const projectKey = (h: SecretHost, p: SecretProject) => `${h.host}|${p.path}|${p.name}`

export function OpsSecrets() {
  const [current, setCurrent] = useState<Session | null>(valid)
  const [picked, setPicked] = useState<string | null>(null)

  const lock = () => {
    if (session) void lockSecrets(session.token).catch(() => undefined)
    session = null
    setCurrent(null)
  }

  useEffect(() => {
    if (!current) return
    const timer = window.setTimeout(lock, Math.max(0, current.expiresAt * 1000 - Date.now()))
    return () => window.clearTimeout(timer)
    // lock touches only the module's session and a state setter
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [current])

  if (!current)
    return (
      <Door
        onOpen={(s) => {
          session = s
          setCurrent(s)
        }}
      />
    )

  const hosts = current.data.hosts
  const all = hosts.flatMap((h) => h.projects.map((p) => ({ h, p })))
  const chosen = all.find(({ h, p }) => projectKey(h, p) === picked) ?? all.find(({ p }) => Object.keys(p.files).length) ?? all[0]
  const files = chosen ? Object.entries(chosen.p.files) : []

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]">
      <Glass title={`secrets · ${hosts.length} hosts`} right={<Countdown until={current.expiresAt} onLock={lock} />} className="flex min-h-0 flex-col">
        <div className="scrollbar-thin -mx-2 min-h-0 flex-1 space-y-3 overflow-auto px-2">
          {hosts.map((h) => (
            <div key={h.host}>
              <div className="flex items-baseline justify-between px-1">
                <span className="text-sm font-semibold text-white/90">{h.host}</span>
                <span className="text-[11px] text-white/35">{h.changedAt ? `changed ${h.changedAt.slice(5, 16).replace('T', ' ')}` : ''}</span>
              </div>
              {h.error && <p className="px-1 text-xs text-warn">{h.error}</p>}
              {h.projects.map((p) => {
                const n = Object.keys(p.files).length
                const active = chosen && projectKey(chosen.h, chosen.p) === projectKey(h, p)
                return (
                  <button
                    key={projectKey(h, p)}
                    type="button"
                    onClick={() => setPicked(projectKey(h, p))}
                    className={`mt-1 flex w-full items-center gap-2 rounded-xl px-2.5 py-1.5 text-left text-sm transition ${active ? 'bg-white/[0.12] text-white' : 'text-white/70 hover:bg-white/[0.06]'}`}
                  >
                    <span className={`h-2 w-2 shrink-0 rounded-full ${p.note ? 'bg-warn' : n ? 'bg-good' : 'bg-white/25'}`} />
                    <span className="min-w-0 flex-1 truncate">{p.name}</span>
                    <span className="shrink-0 text-xs tabular-nums text-white/40">{p.note ? 'not visible' : `${n} files`}</span>
                  </button>
                )
              })}
            </div>
          ))}
        </div>
      </Glass>

      <Glass
        title={chosen ? `${chosen.h.host} · ${chosen.p.name}` : 'project'}
        right={chosen && files.length > 0 ? <CopyButton text={restoreScript(chosen.h.host, chosen.p)} label="copy restore script" /> : undefined}
        className="flex min-h-0 flex-col"
      >
        {chosen && <p className="-mt-2 mb-3 font-mono text-xs text-white/40">{chosen.p.path}</p>}
        {chosen?.p.note && <p className="text-sm text-warn">{chosen.p.note}</p>}
        {chosen && !chosen.p.note && files.length === 0 && <p className="text-sm text-white/40">no nginx, .env or certbot files in this folder</p>}
        {!chosen && <p className="text-sm text-white/40">no agent has sent anything yet: they send within 10 minutes of getting SECRETS_PUBKEY</p>}
        <div className="scrollbar-thin -mx-2 min-h-0 flex-1 space-y-3 overflow-auto px-2 pb-2">
          {files.map(([rel, text]) => (
            <div key={rel} className="rounded-2xl border border-white/10 bg-black/25">
              <div className="flex items-center gap-2 border-b border-white/5 px-3 py-1.5">
                <span className="min-w-0 flex-1 truncate font-mono text-xs text-white/80">{rel}</span>
                <CopyButton text={text} />
              </div>
              <pre className="scrollbar-thin max-h-80 overflow-auto whitespace-pre-wrap break-all px-3 py-2 font-mono text-xs leading-snug text-white/70">{text}</pre>
            </div>
          ))}
        </div>
      </Glass>
    </div>
  )
}
