import React, { useCallback, useEffect, useState } from 'react'
import { CheckCircleFilled, ExclamationMarkCircle, ExternalLink, Reload } from '@openai/apps-sdk-ui/components/Icon'

// Keeps the bridge's own Slack app's permissions and events in step with what
// the bridge needs, through Slack's app manifest API: the same way Slack Bot
// Maker edits its bots. It only ever adds what is missing and keeps anything
// else the app has; Slack then asks for one reinstall when permissions grew.
//
// The workspace's app configuration token (Bot Maker's slack-config-token)
// stays in the key vault: the window borrows it for exactly the manifest
// export and update methods and never sees it.

export const CONFIG_KEY = 'slack-config-token'
const BOT_KEY = 'slack-bot-token'
const SAVED = 'slack-app.json' // { appId, checkedAt }
const CONFIG_TOKEN_PAGE = 'https://api.slack.com/apps'

const CONFIG_REQUEST = {
  key: CONFIG_KEY,
  reason: 'Reads and updates the Slack Bridge app\'s own permissions and events through Slack\'s app manifest API.',
  sites: [{
    host: 'slack.com', methods: ['POST'],
    paths: ['/api/apps.manifest.export', '/api/apps.manifest.update'],
  }],
}

export const SLACK_APP_CSS = `
  .sba-list { margin: 4px 0 0; padding: 0; list-style: none; }
  .sba-item { display: flex; gap: 10px; align-items: flex-start; padding: 7px 0; font-size: 14px; line-height: 1.4; }
  .sba-item svg { flex: none; margin-top: 1px; }
  .sba-item.ok svg { color: var(--green-text); }
  .sba-item.missing svg { color: var(--warning-text); }
  .sba-item code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }
  .sba-msg { font-size: 14px; line-height: 1.5; margin: 0; }
  .sba-msg.bad { color: var(--danger-text); }
  .sba-done { padding: 12px; border-radius: 12px; font-size: 14px; line-height: 1.5;
    background: color-mix(in srgb, var(--green) 10%, transparent); }
  .sba-steps { margin: 10px 0 0; padding-left: 20px; display: flex; flex-direction: column; gap: 8px;
    font-size: 14px; line-height: 1.5; }
  .sba-steps a { color: var(--accent-text); }
  .sba-steps code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px;
    padding: 1px 6px; border-radius: 6px; background: var(--surface-2); }
  .sba-hint { font-size: 13px; color: var(--muted); line-height: 1.5; margin: 12px 0 0; }
  .sba-done a { color: var(--accent-text); font-weight: 600; display: inline-flex; align-items: center; gap: 4px; }
  .sba-fold { margin-top: 16px; border-top: 1px solid var(--border); padding-top: 8px; }
  .sba-fold > summary { cursor: pointer; min-height: 44px; display: flex; align-items: center; gap: 8px;
    font-size: 14px; font-weight: 600; list-style: none; border-radius: 8px; }
  .sba-fold > summary::-webkit-details-marker { display: none; }
  .sba-fold > summary::before { content: ''; width: 7px; height: 7px; flex: none; margin: 0 4px 0 2px;
    border-right: 2px solid var(--muted); border-bottom: 2px solid var(--muted); transform: rotate(-45deg); }
  .sba-fold[open] > summary::before { transform: rotate(45deg); }
  .sba-fold > summary:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .sba-fold > summary span { font-weight: 400; color: var(--muted); }
  .sba-body { padding: 4px 0 4px; }
  @media (prefers-reduced-motion: no-preference) { .sba-fold > summary::before { transition: transform .15s; } }
`

// Which of the bridge's needs this exported manifest lacks, and the manifest
// with them added. Nothing the app already has is removed or changed.
export function planUpdate(manifest, { scopes, events }) {
  const m = manifest || {}
  const haveScopes = new Set(m.oauth_config?.scopes?.bot || [])
  const subs = m.settings?.event_subscriptions || {}
  const haveEvents = new Set(subs.bot_events || [])
  const home = m.features?.app_home || {}
  const missing = {
    scopes: scopes.filter((s) => !haveScopes.has(s)),
    events: events.filter((e) => !haveEvents.has(e)),
    socket: m.settings?.socket_mode_enabled !== true,
    interactive: m.settings?.interactivity?.is_enabled !== true,
    messages: home.messages_tab_enabled !== true || home.messages_tab_read_only_enabled === true,
  }
  const needed = missing.scopes.length || missing.events.length || missing.socket || missing.messages
    || missing.interactive
  if (!needed) return { missing, next: null }
  const oauth = m.oauth_config || {}
  const next = {
    ...m,
    oauth_config: { ...oauth, scopes: { ...(oauth.scopes || {}), bot: [...haveScopes, ...missing.scopes] } },
    settings: {
      ...(m.settings || {}),
      socket_mode_enabled: true,
      // With Socket Mode, button presses arrive over the same connection: no request URL.
      interactivity: { ...(m.settings?.interactivity || {}), is_enabled: true },
      event_subscriptions: { ...subs, bot_events: [...haveEvents, ...missing.events] },
    },
    features: {
      ...(m.features || {}),
      app_home: { ...home, messages_tab_enabled: true, messages_tab_read_only_enabled: false },
    },
  }
  return { missing, next }
}

class Problem extends Error {
  constructor(kind, message) { super(message); this.kind = kind }
}

const SLACK_WORDS = {
  token_expired: 'Your Slack configuration token has expired (they last 12 hours). Paste a fresh one into slack-config-token in Settings › Keys, then check again.',
  invalid_auth: 'Slack didn\'t accept the configuration token. Paste a fresh one into slack-config-token in Settings › Keys.',
  token_revoked: 'That configuration token was revoked. Paste a fresh one into slack-config-token in Settings › Keys.',
  app_not_found: 'Slack can\'t find the bridge\'s app, or your configuration token can\'t manage it. The token must come from someone who can manage this Slack app.',
  no_permission: 'Your configuration token isn\'t allowed to manage the bridge\'s Slack app.',
  ratelimited: 'Slack asked us to slow down. Try again in a minute.',
}

async function slackCall(token, key, method, params) {
  let res
  try {
    res = await fetch(`/api/keys/use/${key}/slack.com/api/${method}`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams(params).toString(),
    })
  } catch {
    throw new Problem('network', 'Couldn\'t reach Slack. Check the connection and try again.')
  }
  if (res.headers.get('X-Vault-Denied')) throw new Problem('vault', 'Slack Bridge isn\'t allowed to use that token yet.')
  const body = await res.json().catch(() => null)
  if (!body) throw new Problem('network', `Slack answered unexpectedly (HTTP ${res.status}).`)
  if (body.ok) return body
  const code = body.error || 'unknown_error'
  if (code === 'invalid_manifest') {
    const details = (body.errors || []).map((e) => e.message).join('; ')
    throw new Problem('slack', `Slack refused the change${details ? `: ${details}` : '.'}`)
  }
  throw new Problem('slack', SLACK_WORDS[code] || `Slack said: ${code}.`)
}

// The bridge's own Slack app, found from its bot token.
async function findAppId(token) {
  const who = await slackCall(token, BOT_KEY, 'auth.test', {})
  const info = await slackCall(token, BOT_KEY, 'bots.info', { bot: who.bot_id })
  if (!info.bot?.app_id) throw new Problem('slack', 'Slack didn\'t say which app the bot belongs to.')
  return info.bot.app_id
}

async function askForConfigKey(token) {
  const res = await fetch('/api/keys/requests', {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    body: JSON.stringify(CONFIG_REQUEST),
  })
  if (!res.ok) throw new Problem('network', 'Möbius couldn\'t reach your key vault.')
  return (await res.json()).status
}

const LABEL = {
  socket: 'Socket Mode on',
  interactive: 'Interactivity on, for the Approve and Decline buttons',
  messages: 'App Home Messages tab on, and people may send messages',
}

export function SlackApp({ token, needs, botReady }) {
  // phase: idle | checking | needs-key | ready | saving | saved | error
  const [phase, setPhase] = useState('idle')
  const [message, setMessage] = useState('')
  const [appId, setAppId] = useState('')
  const [plan, setPlan] = useState(null)
  const [manifest, setManifest] = useState(null)
  const [reinstall, setReinstall] = useState(false)

  const check = useCallback(async () => {
    setPhase('checking'); setMessage('')
    try {
      const status = await askForConfigKey(token)
      if (status !== 'granted') {
        setPhase('needs-key')
        setMessage(status === 'denied'
          ? 'You declined Slack Bridge’s use of your Slack configuration token. Allow it in Settings › Keys › slack-config-token to edit the app from here.'
          : status === 'paused'
            ? 'Slack Bridge’s use of your Slack configuration token is paused. Switch it back on in Settings › Keys › slack-config-token.'
            : 'Allow Slack Bridge to use your Slack configuration token in the dialog, then check again. If you don’t have one, create it under “Your App Configuration Tokens” on api.slack.com/apps and save it as slack-config-token.')
        return
      }
      const id = appId || await findAppId(token)
      setAppId(id)
      const exported = await slackCall(token, CONFIG_KEY, 'apps.manifest.export', { app_id: id })
      setManifest(exported.manifest)
      setPlan(planUpdate(exported.manifest, needs))
      setPhase('ready')
      try { await window.mobius.storage.set(SAVED, { appId: id, checkedAt: Date.now() }) } catch { /* only a hint */ }
    } catch (err) {
      setPhase('error'); setMessage(err.message || 'Couldn’t check the Slack app.')
    }
  }, [token, appId, needs])

  // Remember the app found last time, so a check skips that lookup. Checking
  // itself waits for a tap: configuration tokens last 12 hours, so checking on
  // every open mostly reported an expired token.
  useEffect(() => {
    window.mobius.storage.get(SAVED).then((saved) => {
      if (saved?.appId) setAppId(saved.appId)
    }).catch(() => {})
  }, [])

  async function save() {
    if (!plan?.next) return
    setPhase('saving'); setMessage('')
    try {
      const result = await slackCall(token, CONFIG_KEY, 'apps.manifest.update', {
        app_id: appId, manifest: JSON.stringify(plan.next),
      })
      setReinstall(!!result.permissions_updated)
      setManifest(plan.next)
      setPlan(planUpdate(plan.next, needs))
      setPhase('saved')
    } catch (err) {
      setPhase('error'); setMessage(err.message || 'Couldn’t update the Slack app.')
    }
  }

  const busy = phase === 'checking' || phase === 'saving'
  const items = plan ? [
    ...needs.scopes.map((s) => ({ key: s, text: <>Permission <code>{s}</code></>, ok: !plan.missing.scopes.includes(s) })),
    ...needs.events.map((e) => ({ key: e, text: <>Event <code>{e}</code></>, ok: !plan.missing.events.includes(e) })),
    { key: 'socket', text: LABEL.socket, ok: !plan.missing.socket },
    { key: 'interactive', text: LABEL.interactive, ok: !plan.missing.interactive },
    { key: 'messages', text: LABEL.messages, ok: !plan.missing.messages },
  ] : []
  const missingCount = items.filter((i) => !i.ok).length
  const name = manifest?.display_information?.name

  return (
    <details className="sba-fold">
      <summary>Check and fix it from Möbius <span>(optional)</span></summary>
      <div className="sba-body">
      {!botReady ? (
        <p className="sba-msg">Add the Slack tokens first. Then Slack Bridge can check and edit its Slack app’s permissions from here.</p>
      ) : !plan ? (
        <>
          <p className="sba-msg">Instead of the steps above, Möbius can check the bridge’s Slack app and add any permission or event it’s missing. Useful when a new version of the bridge needs something new.</p>
          <p className="sba-msg" style={{ marginTop: 10 }}>Editing uses a Slack <b>configuration token</b>. It stays in your Möbius key vault and is only ever sent to slack.com. This app never sees it. If Slack Bot Maker is connected to this workspace, the same token works, and you only allow it.</p>
          <ol className="sba-steps">
            <li>Open <a href={CONFIG_TOKEN_PAGE} target="_blank" rel="noreferrer">Slack’s apps page</a>, scroll to <b>Your App Configuration Tokens</b> and press <b>Generate Token</b>.</li>
            <li>Pick the bridge’s workspace, then copy the <b>Access Token</b> (it starts with <code>xoxe.xoxp-</code>).</li>
            <li>Press <b>Check Slack app</b> below. Möbius asks you to allow it, and that’s where you paste the token.</li>
          </ol>
        </>
      ) : null}

      {plan && (
        <>
          <p className="sba-msg">
            {missingCount === 0
              ? <>{name ? <b>{name}</b> : 'The Slack app'} has everything the bridge needs.</>
              : <>{name ? <b>{name}</b> : 'The Slack app'} is missing {missingCount} {missingCount === 1 ? 'thing' : 'things'} the bridge needs.</>}
          </p>
          {missingCount > 0 && (
            <ul className="sba-list">
              {items.filter((i) => !i.ok).map((i) => (
                <li key={i.key} className="sba-item missing">
                  <ExclamationMarkCircle width={18} height={18} aria-hidden="true" /><span>{i.text}</span>
                </li>
              ))}
            </ul>
          )}
          <details style={{ marginTop: 8 }}>
            <summary className="sb-row-hint" style={{ cursor: 'pointer', minHeight: 32, display: 'flex', alignItems: 'center' }}>
              Everything the bridge needs ({items.length - missingCount} of {items.length} set)
            </summary>
            <ul className="sba-list">
              {items.map((i) => (
                <li key={i.key} className={`sba-item ${i.ok ? 'ok' : 'missing'}`}>
                  {i.ok ? <CheckCircleFilled width={18} height={18} aria-hidden="true" />
                    : <ExclamationMarkCircle width={18} height={18} aria-hidden="true" />}
                  <span>{i.text}</span>
                </li>
              ))}
            </ul>
          </details>
        </>
      )}

      {phase === 'saved' && (
        <div className="sba-done" role="status" style={{ marginTop: 12 }}>
          Saved in Slack.{reinstall ? (
            <> Its permissions grew, so Slack needs one reinstall before they apply:{' '}
              <a href={`https://api.slack.com/apps/${appId}/install-on-team`} target="_blank" rel="noreferrer">
                Reinstall in Slack<ExternalLink width={14} height={14} aria-hidden="true" />
              </a>. The bot token normally stays the same.</>
          ) : ' Nothing to reinstall.'}
        </div>
      )}

      {message && <p className={`sba-msg ${phase === 'error' ? 'bad' : ''}`} role={phase === 'error' ? 'alert' : undefined} style={{ marginTop: 10 }}>{message}</p>}

      {botReady && (
        <>
        <div className="sb-actions">
          {plan?.next && phase !== 'saved' && (
            <button type="button" className="sb-btn" onClick={save} disabled={busy}>
              {phase === 'saving' ? 'Saving…' : `Add ${missingCount === 1 ? 'it' : `all ${missingCount}`} to Slack`}
            </button>
          )}
          <button type="button" className={plan?.next && phase !== 'saved' ? 'sb-btn quiet' : 'sb-btn'} onClick={check} disabled={busy}>
            <Reload width={18} height={18} />{phase === 'checking' ? 'Checking…' : plan ? 'Check again' : 'Check Slack app'}
          </button>
        </div>
        <p className="sba-hint">Slack’s configuration tokens last 12 hours. When one runs out, this section tells you and you paste a fresh one into <b>slack-config-token</b> in Settings › Keys.</p>
        </>
      )}
      </div>
    </details>
  )
}
