export function declaredDefaultHeader(conf: string, name: string): string {
  const directive = new RegExp(`^\\s*add_header\\s+${name}\\s+(?:"([^"]*)"|([^\\s;]+))\\s+always;`, 'im').exec(conf)
  if (!directive) throw new Error(`ui/nginx.conf declares no always-on ${name} header`)
  const value = directive[1] ?? directive[2]
  if (!value.startsWith('$')) return value
  const block = Array.from(
    conf.matchAll(/^map\s+\$(?:request_uri|upstream_http_cross_origin_resource_policy)\s+(\$\w+)\s*\{([\s\S]*?)^\}/gm),
  )
    .find(([, variable]) => variable === value)
  const fallback = /^\s*default\s+(?:"([^"]*)"|([^\s;]+));/m.exec(block?.[2] ?? '')
  if (!fallback) throw new Error(`ui/nginx.conf declares no default for ${value} (${name})`)
  return fallback[1] ?? fallback[2]
}
