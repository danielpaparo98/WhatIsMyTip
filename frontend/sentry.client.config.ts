// GlitchTip client-side error tracking (sentry.client.config.ts).
//
// The @sentry/nuxt module auto-bundles this file into the client build —
// no plugin registration needed.  GlitchTip (self-hosted at
// errors.whatismytip.com) is Sentry-protocol compatible: error capture is
// on by default, everything else below is deliberately ABSENT:
//
//   - NO tracesSampleRate / tracesSampler  → tracing fully disabled
//     (setting it to 0 would keep instrumentation without sending —
//     omitting it removes the overhead entirely)
//   - NO replayIntegration()               → GlitchTip can't ingest replay
//   - NO feedbackIntegration()             → no user-facing widget
//
// Behaviour matrix:
//   - Dev / branch previews: NUXT_PUBLIC_SENTRY_DSN unset → runtimeConfig
//     ships an empty DSN → `enabled: false` → the SDK constructs no
//     transport and never calls home (mirrors the Umami plugin contract).
//   - Prod: DSN set at BUILD_TIME on the App Platform static_site
//     component.  A DSN is a public value by design.
//
// Prerender safety: under nitro.preset = 'static' the module never
// initialises the SDK during prerender — only real browser sessions do.

import * as Sentry from '@sentry/nuxt'

const config = useRuntimeConfig()

Sentry.init({
  dsn: config.public.sentry.dsn,
  enabled: !!config.public.sentry.dsn,
  environment: 'production',
})
