import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react'
import {
  CaretDown,
  CaretUp,
  Check,
  Copy,
  VideoCameraSlash,
  InstagramLogo,
  SpeakerSlash,
} from '@phosphor-icons/react'
import {
  clock,
  count,
  date,
  fields,
  mediaUrl,
  metric,
  names,
  reelUrl,
  type Details,
  type Reel,
  type Measurement,
} from './data'
import { Badge, Close, Modal, Original, Poster, Profiles } from './common'

const tabs = ['Карточка', 'Замеры', 'Расшифровка'] as const
const speech: Record<string, string> = {
  no_speech: 'Речь не распознана',
  silence: 'В записи тишина',
  unavailable: 'Нет звуковой дорожки',
}

function Trend({ points }: { points: Measurement[] }) {
  const values = points.map((p) => p.value)
  const low = Math.min(...values),
    high = Math.max(...values)
  const first = Date.parse(points[0].at)
  const duration = Date.parse(points[points.length - 1].at) - first
  if (!duration || duration < 0) return null
  const coordinates = points.map((p) => ({
    x: 5 + (310 * (Date.parse(p.at) - first)) / duration,
    y: high === low ? 24 : 42 - (36 * (p.value - low)) / (high - low),
  }))
  return (
    <svg className="trend" viewBox="0 0 320 48" aria-hidden="true">
      <path d="M5 42H315 M5 24H315 M5 6H315" stroke="var(--color-stroke)" strokeDasharray="3 4" />
      <polyline
        points={coordinates.map((p) => p.x + ',' + p.y).join(' ')}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
      />
      {coordinates.map((p, i) => (
        <circle key={i} cx={p.x} cy={p.y} r={3} fill="currentColor" />
      ))}
    </svg>
  )
}

function History({ info }: { info: Details }) {
  if (!info.history.length) return <p className="muted">Счётчики недоступны.</p>
  return (
    <div className="history">
      {fields.map((field) => {
        const points = info.history.filter((m) => m.field === field)
        if (!points.length) return null
        const first = points[0],
          last = points[points.length - 1]
        const delta = last.value - first.value
        const exact =
          points.length > 1 &&
          !first.rounded &&
          !last.rounded &&
          first.source === last.source &&
          first.at !== last.at
        return (
          <section key={field}>
            <h3>
              {names[field]}
              {exact && (
                <span className="change">
                  {delta > 0 ? '+' : ''}
                  {count(delta)}
                </span>
              )}
            </h3>
            {points.length > 1 && <Trend points={points} />}
            {points.map((m, i) => (
              <div className="measurement" key={i} title={m.at}>
                <div>
                  {date(m.at, true)}
                  <span>{m.source === 'feed' ? 'Лента' : 'Профиль'}</span>
                </div>
                <strong title={m.raw}>{metric(m)}</strong>
              </div>
            ))}
          </section>
        )
      })}
      <p className="muted text-xs leading-relaxed">
        Изменение указано между первым и последним точными замерами из одного источника. Знак ≈ означает
        округление.
      </p>
    </div>
  )
}

function Analysis({
  info,
  seek,
  playable,
}: {
  info: Details
  seek: (ms: number) => void
  playable: boolean
}) {
  const ai = info.judgment
  if (!ai) return <p className="muted">Решения ИИ пока нет.</p>
  return (
    <section className="analysis">
      <h3>
        Решение ИИ <span>{ai.decision}</span>
      </h3>
      <p>{ai.reason}</p>
      {ai.quotes.map((q, i) => (
        <blockquote key={i}>«{q.text}»</blockquote>
      ))}
      {ai.frames.length > 0 && (
        <div className="flex items-center gap-2 flex-wrap">
          <span className="muted text-xs">Кадры</span>
          {ai.frames.map((f, i) => (
            <button key={i} className="timecode" disabled={!playable} onClick={() => seek(f.time_ms)}>
              {clock(f.time_ms)}
            </button>
          ))}
        </div>
      )}
      {ai.missing.length > 0 && <p className="muted">{ai.missing.join(' · ')}</p>}
      <time className="muted text-xs">{date(new Date(ai.created_at * 1000).toISOString(), true)}</time>
    </section>
  )
}
function CopyLink({ reel }: { reel: Reel }) {
  const [status, set] = useState<'ready' | 'ok' | 'failed'>('ready')
  useEffect(() => {
    if (status === 'ok') {
      const id = setTimeout(() => set('ready'), 1800)
      return () => clearTimeout(id)
    }
  }, [status])
  return (
    <>
      <button
        className="icon-btn border-btn"
        aria-label="Скопировать ссылку"
        title="Скопировать ссылку"
        onClick={async () => {
          try {
            await navigator.clipboard.writeText(reelUrl(reel))
            set('ok')
          } catch {
            set('failed')
          }
        }}
      >
        {status === 'ok' ? <Check /> : <Copy />}
      </button>
      {status === 'failed' && (
        <input
          className="w-full"
          readOnly
          aria-label="Ссылка на Reel"
          value={reelUrl(reel)}
          onFocus={(e) => e.target.select()}
        />
      )}
    </>
  )
}
function Info({
  reel: r,
  video,
  revision,
  playable,
}: {
  reel: Reel
  video: RefObject<HTMLVideoElement | null>
  revision?: Date
  playable: boolean
}) {
  const [tab, setTab] = useState<(typeof tabs)[number]>('Карточка')
  const [info, setInfo] = useState<Details>()
  const [error, setError] = useState(false)
  const [attempt, retry] = useState(0)
  useEffect(() => {
    const job = new AbortController()
    setError(false)
    fetch('/api/reels/' + encodeURIComponent(r.code), { signal: job.signal })
      .then((resp) => {
        if (!resp.ok) throw Error()
        return resp.json()
      })
      .then((json) => {
        if (!job.signal.aborted) setInfo(json)
      })
      .catch(() => {
        if (!job.signal.aborted) setError(true)
      })
    return () => job.abort()
  }, [r.code, attempt, revision])
  function seek(ms: number) {
    const player = video.current
    if (!player) return
    player.currentTime = ms / 1000
    void player.play().catch(() => {})
  }
  return (
    <div className="info">
      <div className="px-5 pt-4 sm:px-6">
        <Profiles reel={r} />
      </div>
      <nav className="tabs" aria-label="Сведения о ролике">
        {tabs.map((name) => (
          <button key={name} onClick={() => setTab(name)} aria-pressed={tab === name}>
            {name}
          </button>
        ))}
      </nav>
      <div className="info-body" key={tab} tabIndex={0}>
        {tab === 'Карточка' && (
          <>
            <div className="metrics">
              {fields.map((k) => (
                <div
                  key={k}
                  title={metric(r.metrics[k]) + ' · ' + date(r.metrics[k]?.at ?? null, true)}
                >
                  <span>{names[k]}</span>
                  <strong>{metric(r.metrics[k])}</strong>
                </div>
              ))}
            </div>
            <dl className="dates">
              <div>
                <dt>Публикация</dt>
                <dd>{date(r.published, true)}</dd>
              </div>
              <div>
                <dt>Первый сбор</dt>
                <dd>{date(r.collected, true)}</dd>
              </div>
              <div>
                <dt>Показов в базе</dt>
                <dd>{r.shows}</dd>
              </div>
            </dl>
            <section>
              <div className="flex items-center justify-between">
                <h3>Моя оценка</h3>
                <Badge reel={r} />
              </div>
              {r.reason && <p className="mt-2">{r.reason}</p>}
              {r.note && <p className="note">{r.note}</p>}
            </section>
            {r.caption && (
              <section>
                <h3>Описание</h3>
                <p className="whitespace-pre-line" dir="auto">
                  {r.caption}
                </p>
              </section>
            )}
            {info && <Analysis info={info} seek={seek} playable={playable} />}
          </>
        )}
        {tab === 'Замеры' && info && <History info={info} />}
        {tab === 'Расшифровка' &&
          info &&
          (info.segments.length ? (
            info.segments.map((seg, i) => (
              <button
                key={i}
                className="segment"
                disabled={!playable}
                onClick={() => seek(seg.start_ms)}
              >
                <span className="timecode">{clock(seg.start_ms)}</span>
                <span>{seg.text}</span>
              </button>
            ))
          ) : (
            <p className="muted">{speech[r.speech ?? ''] ?? 'Расшифровки пока нет.'}</p>
          ))}
        {error ? (
          <button className="subtle" onClick={() => retry(attempt + 1)}>
            Ошибка загрузки. Повторить
          </button>
        ) : (
          !info && <div className="skeleton h-14 rounded-lg" aria-label="Загрузка подробностей" />
        )}
      </div>
      <footer className="flex items-center gap-2 flex-wrap">
        <Original reel={r} full />
        <CopyLink reel={r} />
      </footer>
    </div>
  )
}
type Props = {
  items: Reel[]
  code: string
  feed: boolean
  move: (code: string) => void
  close: () => void
  revision?: Date
}
export function Player({ items, code, feed, move, close, revision }: Props) {
  const index = Math.max(
    0,
    items.findIndex((i) => i.code === code),
  )
  const r = items[index]
  const video = useRef<HTMLVideoElement>(null)
  const muted = useRef(feed)
  const wheelAt = useRef(0)
  const touch = useRef(0)
  const [format, setFormat] = useState<'webm' | 'mp4' | 'fail'>('webm')
  const ready = r.video && format !== 'fail'
  function step(dir: number) {
    const next = items[index + dir]
    if (next) {
      setFormat('webm')
      move(next.code)
    }
  }
  // После прокрутки клавиши должны работать с новым индексом уже в первом кадре.
  useLayoutEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.altKey || e.ctrlKey || e.metaKey || e.target instanceof HTMLInputElement) return
      const player = video.current
      if (['ArrowDown', 'ArrowRight', 'ArrowUp', 'ArrowLeft'].includes(e.key)) {
        e.preventDefault()
        step(['ArrowDown', 'ArrowRight'].includes(e.key) ? 1 : -1)
      } else if (
        e.key === ' ' &&
        player &&
        e.target !== player &&
        !(e.target instanceof HTMLButtonElement)
      ) {
        // При фокусе на самом плеере пробел уже обрабатывается браузером.
        e.preventDefault()
        if (player.paused) void player.play().catch(() => {})
        else player.pause()
      } else if (e.code === 'KeyM' && player) player.muted = !player.muted
    }
    const hide = () => {
      if (document.hidden) video.current?.pause()
    }
    window.addEventListener('keydown', onKey)
    document.addEventListener('visibilitychange', hide)
    return () => {
      window.removeEventListener('keydown', onKey)
      document.removeEventListener('visibilitychange', hide)
    }
  })
  useEffect(() => {
    const v = video.current
    if (!v) return
    v.muted = muted.current
    void v.play().catch(() => {
      if (video.current === v && !v.muted && v.paused) {
        v.muted = true
        void v.play().catch(() => {})
      }
    })
  }, [r.code, format])
  return (
    <Modal
      title={feed ? 'Лента Reels' : 'Просмотр Reel'}
      variant={'player' + (feed ? ' feed' : '')}
      close={close}
    >
      <div
        className="stage"
        onWheel={(e) => {
          if (!feed || Math.abs(e.deltaY) < 9 || e.ctrlKey) return
          const now = performance.now(),
            elapsed = now - wheelAt.current
          wheelAt.current = now
          if (elapsed > 240) step(Math.sign(e.deltaY))
        }}
        onTouchStart={(e) => (touch.current = e.touches[0].clientY)}
        onTouchEnd={(e) => {
          const distance = touch.current - e.changedTouches[0].clientY
          if (feed && Math.abs(distance) > 75) step(Math.sign(distance))
        }}
      >
        {ready ? (
          <video
            key={r.code + format}
            controls
            playsInline
            loop
            ref={video}
            preload="auto"
            poster={mediaUrl(r) + '?poster=true'}
            src={mediaUrl(r) + (format === 'mp4' ? '?mp4=true' : '')}
            onVolumeChange={(e) => (muted.current = e.currentTarget.muted)}
            onError={() => setFormat(format === 'webm' ? 'mp4' : 'fail')}
          />
        ) : (
          <div className="missing">
            <Poster reel={r} />
            <span>
              <VideoCameraSlash size={23} />
              Видео недоступно
              <Original reel={r} full />
            </span>
          </div>
        )}
        {ready && !r.audio && (
          <span className="silent">
            <SpeakerSlash />
            Запись без звука
          </span>
        )}
      </div>
      <section className="panel">
        <div className="player-head">
          <span className="flex gap-2 items-center">
            <InstagramLogo size={19} />
            {feed ? 'Лента' : 'Reel'}
            <span className="muted">
              {index + 1} / {items.length}
            </span>
          </span>
          <div className="flex items-center gap-1">
            <button
              onClick={() => step(-1)}
              disabled={!index}
              aria-label="Предыдущий Reel"
              title="Предыдущий Reel"
              className="icon-btn"
            >
              <CaretUp />
            </button>
            <button
              onClick={() => step(1)}
              disabled={index === items.length - 1}
              aria-label="Следующий Reel"
              title="Следующий Reel"
              className="icon-btn"
            >
              <CaretDown />
            </button>
            <Close onClick={close} />
          </div>
        </div>
        <Info key={r.code} reel={r} video={video} revision={revision} playable={ready} />
      </section>
    </Modal>
  )
}
