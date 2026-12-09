import { test } from '@playwright/test'
import { runCompose } from './compose'
import { EXTERNAL_STACK_URL } from './stack'

test('the Compose service image supplies its revision to trace metadata', () => {
  test.skip(EXTERNAL_STACK_URL !== null, 'The suite does not own this stack.')
  const expected = process.env.SERVICE_VERSION || process.env.GITHUB_SHA?.slice(0, 7) || 'unknown'
  // No runtime version override, trace submission or provider credentials.
  runCompose(
    'exec', '-T', 'service', 'python', '-c',
    [
      'import sys',
      'from service.tracing import trace_metadata',
      'actual = trace_metadata(model="probe", mode="sage")["service_version"]',
      'if actual != sys.argv[1]: raise SystemExit(f"service version mismatch: {actual!r} != {sys.argv[1]!r}")',
    ].join('\n'),
    expected,
  )
})
