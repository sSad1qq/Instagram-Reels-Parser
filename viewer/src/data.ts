import { useCallback, useEffect, useRef, useState } from 'react'

export const fields = ['views', 'likes', 'comments', 'reposts', 'shares'] as const
export type Field = (typeof fields)[number]
export const names: Record<Field, string> = {
  views: 'Просмотры',
  likes: 'Лайки',
  comments: 'Комментарии',
  reposts: 'Репосты',
  shares: 'Отправки',
}
export const ratings = ['yes', 'no', 'unsure', 'unrated'] as const
export type Rating = (typeof ratings)[number]
export type Page = 'all' | 'authors' | 'stats' | Rating
export type View = 'grid' | 'table' | 'feed'
export type Sorting = Field | 'collected' | 'published' | 'author'
export const sortLabels: Record<Sorting, string> = {
  collected: 'Дата сбора',
  published: 'Дата публикации',
  ...names,
  author: 'Автор',
}
export type Metric = { value: number; rounded: boolean; at: string }
export type Reel = {
  code: string
  collected: string
  published: string | null
  shows: number
  caption: string | null
  authors: string[]
  metrics: Partial<Record<Field, Metric>>
  rating: Exclude<Rating, 'unrated'> | null
  reason: string | null
  note: string | null
  poster: number | null
  video: boolean
  audio: boolean
  speech: string | null
  decision: string | null
}
export type Catalog = {
  items: Reel[]
  sessions: number
  skipped: number
  trial: string | null
  ratings: Record<Exclude<Rating, 'unrated'>, string>
}
export type Measurement = Metric & { field: Field; raw: string; source: 'profile' | 'feed' }
type Segment = { start_ms: number; end_ms: number; text: string }
export type Details = {
  segments: Segment[]
  history: Measurement[]
  judgment: null | {
    decision: string
    reason: string
    created_at: number
    interaction: string | null
    frames: { number: number; time_ms: number }[]
    quotes: Segment[]
    missing: string[]
  }
}
export const labels = (data?: Catalog) => ({
  all: 'Все Reels',
  authors: 'Авторы',
  stats: 'Аналитика',
  yes: 'Халяль',
  no: 'Харам',
  unsure: 'Не уверен',
  unrated: 'Без оценки',
  ...data?.ratings,
})
export const reelUrl = (r: Reel) => 'https://www.instagram.com/reel/' + encodeURIComponent(r.code) + '/'
export const authorUrl = (name: string) => 'https://www.instagram.com/' + encodeURIComponent(name) + '/'
export const mediaUrl = (r: Reel, n = 0) => '/api/media/' + encodeURIComponent(r.code) + '/' + n
export const ratingOf = (item: Reel): Rating => item.rating ?? 'unrated'
export const count = (value: number) => value.toLocaleString('ru-RU')
function compact(n: number) {
  const scale = n >= 1e9 ? 1e9 : n >= 1e6 ? 1e6 : 1e3
  return (
    (n / scale).toLocaleString('ru-RU', { maximumFractionDigits: 1 }) +
    (scale === 1e9 ? ' млрд' : scale === 1e6 ? ' млн' : ' К')
  )
}
export function number(value: number, short = false, rounded = false) {
  return (rounded ? '≈' : '') + (short && value >= 1000 ? compact(value) : count(value))
}
export function metric(m?: Metric, short = false) {
  return m ? number(m.value, short, m.rounded) : '—'
}
const dateOnly = /^\d{4}-\d{2}-\d{2}$/
// ISO-день без времени иначе разбирается как полночь UTC и может сместиться на день.
const localTime = (text: string) => Date.parse(dateOnly.test(text) ? text + 'T00:00:00' : text)

export function date(text: string | null, time = false) {
  if (!text) return '—'
  const d = new Date(localTime(text))
  if (Number.isNaN(+d)) return '—'
  return d
    .toLocaleString('ru-RU', {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
      ...(time && !dateOnly.test(text) ? { hour: '2-digit', minute: '2-digit' } : {}),
    })
    .replace(' г.', '')
}
export function day(iso: string) {
  const d = new Date(iso)
  return [
    d.getFullYear(),
    String(d.getMonth() + 1).padStart(2, '0'),
    String(d.getDate()).padStart(2, '0'),
  ].join('-')
}
export const clock = (ms: number) =>
  [Math.floor(ms / 60000), Math.floor(ms / 1000) % 60].map((n) => String(n).padStart(2, '0')).join(':')

export const defaults = {
  author: '',
  from: '',
  to: '',
  viewMin: '',
  viewMax: '',
  likeMin: '',
  video: '',
  speech: '',
  decision: '',
  repeated: false,
}
export type Filters = typeof defaults
export function selected(
  items: Reel[],
  page: Page,
  query: string,
  f: Filters,
  sort: Sorting,
  asc: boolean,
) {
  const words = query.toLowerCase().trim().split(/\s+/).filter(Boolean)
  const list = items.filter((r) => {
    if (page !== 'all' && page !== ratingOf(r)) return false
    if (f.author && !r.authors.includes(f.author)) return false
    if (f.repeated && r.shows < 2) return false
    if ((f.from && day(r.collected) < f.from) || (f.to && day(r.collected) > f.to)) return false
    if (
      (f.video === 'video' && !r.video) ||
      (f.video === 'audio' && !r.audio) ||
      (f.video === 'none' && r.video)
    )
      return false
    if (
      (f.speech === 'speech' && r.speech !== 'speech') ||
      (f.speech === 'none' && r.speech === 'speech')
    )
      return false
    if (f.decision && (r.decision ?? 'none') !== f.decision) return false
    const views = r.metrics.views?.value
    if (
      (f.viewMin && (views === undefined || views < +f.viewMin)) ||
      (f.viewMax && (views === undefined || views > +f.viewMax)) ||
      (f.likeMin && (r.metrics.likes?.value ?? -1) < +f.likeMin)
    )
      return false
    if (!words.length) return true
    const haystack = [reelUrl(r), r.caption, ...r.authors.map((a) => '@' + a), r.reason, r.note]
      .join(' ')
      .toLowerCase()
    return words.every((w) => haystack.includes(w))
  })
  const value = (r: Reel) => {
    if (sort === 'author') return r.authors[0]?.toLowerCase()
    if (sort === 'published' || sort === 'collected') {
      const t = localTime(r[sort] ?? '')
      return Number.isNaN(t) ? undefined : t
    }
    return r.metrics[sort]?.value
  }
  return list.sort((a, b) => compare(value(a), value(b), asc))
}
export function compare(x: string | number | undefined, y: string | number | undefined, asc: boolean) {
  if (x === undefined || y === undefined) return Number(x === undefined) - Number(y === undefined)
  return (asc ? 1 : -1) * (typeof x === 'string' ? x.localeCompare(String(y), 'ru') : x - Number(y))
}
export function totals(items: Reel[], key: Field) {
  const values = items.flatMap((r) => r.metrics[key] ?? [])
  return {
    value: values.length ? values.reduce((sum, m) => sum + m.value, 0) : undefined,
    known: values.length,
    rounded: values.some((m) => m.rounded),
  }
}
export function byAuthor(items: Reel[]) {
  const authors = new Map<string, Reel[]>()
  for (const r of items)
    for (const name of r.authors) {
      if (!authors.has(name)) authors.set(name, [])
      authors.get(name)!.push(r)
    }
  return Array.from(authors, ([name, reels]) => ({
    name,
    reels,
    totals: Object.fromEntries(fields.map((k) => [k, totals(reels, k)])) as Record<
      Field,
      ReturnType<typeof totals>
    >,
  }))
}

export function useCatalog() {
  const [data, setData] = useState<Catalog>()
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  const [updated, setUpdated] = useState<Date>()
  const tag = useRef('')
  const active = useRef<AbortController | null>(null)
  const refresh = useCallback(async () => {
    if (active.current) return
    const job = (active.current = new AbortController())
    setBusy(true)
    const timeout = setTimeout(() => job.abort(), 15000)
    try {
      const response = await fetch('/api/catalog', {
        signal: job.signal,
        headers: tag.current ? { 'If-None-Match': tag.current } : {},
      })
      if (response.status !== 304) {
        if (!response.ok) throw Error()
        const next = await response.json()
        tag.current = response.headers.get('etag') ?? ''
        setData(next)
      }
      setError(false)
      setUpdated(new Date())
    } catch {
      if (active.current === job) setError(true)
    } finally {
      clearTimeout(timeout)
      if (active.current === job) {
        setBusy(false)
        active.current = null
      }
    }
  }, [])
  useEffect(() => {
    const update = () => {
      if (!document.hidden) void refresh()
    }
    void refresh()
    const timer = setInterval(update, 15000)
    document.addEventListener('visibilitychange', update)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', update)
      active.current?.abort()
      active.current = null
    }
  }, [refresh])
  return { data, error, refresh, busy, updated }
}
