import { useEffect, useRef, useState } from 'react'
import {
  ArrowDown,
  ArrowUp,
  ChatCircle,
  Eye,
  VideoCameraSlash,
  Heart,
  Play,
} from '@phosphor-icons/react'
import { motion } from 'framer-motion'
import { date, fields, mediaUrl, metric, names, type Reel, type Sorting } from './data'
import { Badge, Original, Poster } from './common'

type Actions = { open: (r: Reel) => void; author: (name: string) => void }

function Usernames({ reel: r, author }: { reel: Reel; author: Actions['author'] }) {
  return (
    <div className="users">
      {r.authors.length ? (
        r.authors.map((a) => (
          <button title={'Все ролики @' + a} key={a} onClick={() => author(a)}>
            @{a}
          </button>
        ))
      ) : (
        <span className="muted">Автор неизвестен</span>
      )}
    </div>
  )
}
function Preview({
  reel: r,
  open,
  small = false,
}: {
  reel: Reel
  open: Actions['open']
  small?: boolean
}) {
  const [play, setPlay] = useState(false)
  const [mp4, setMp4] = useState(false)
  const timer = useRef<number>(0)
  const stop = () => {
    clearTimeout(timer.current)
    setPlay(false)
  }
  useEffect(() => {
    document.addEventListener('visibilitychange', stop)
    return () => {
      clearTimeout(timer.current)
      document.removeEventListener('visibilitychange', stop)
    }
  }, [])
  return (
    <button
      className={'preview ' + (small ? 'mini' : '')}
      aria-label={'Открыть Reel ' + (r.authors[0] ?? r.code)}
      onPointerEnter={(e) => {
        if (
          e.pointerType === 'mouse' &&
          r.video &&
          !window.matchMedia('(prefers-reduced-motion: reduce)').matches
        )
          timer.current = window.setTimeout(() => setPlay(true), 220)
      }}
      onPointerLeave={stop}
      onClick={() => {
        stop()
        open(r)
      }}
    >
      <Poster reel={r} />
      {play && r.video && (
        <video
          muted
          playsInline
          loop
          autoPlay
          src={mediaUrl(r) + (mp4 ? '?mp4=true' : '')}
          onError={() => (mp4 ? stop() : setMp4(true))}
        />
      )}
      {small ? (
        <Play weight="fill" className="center-icon" />
      ) : (
        <>
          <span className="overlay" />
          <Badge reel={r} />
          {!r.video && (
            <span className="unavailable">
              <VideoCameraSlash size={17} />
              Без записи
            </span>
          )}
          <span className="numbers">
            <span title="Просмотры">
              <Eye />
              {metric(r.metrics.views, true)}
            </span>
            <span title="Лайки">
              <Heart />
              {metric(r.metrics.likes, true)}
            </span>
            <span title="Комментарии">
              <ChatCircle />
              {metric(r.metrics.comments, true)}
            </span>
          </span>
        </>
      )}
    </button>
  )
}
export function Gallery({ items, open, author }: { items: Reel[] } & Actions) {
  return (
    <div className="gallery">
      {items.map((r, i) => (
        <motion.article
          key={r.code}
          layout="position"
          initial={{ opacity: 0, y: 6 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{
            duration: 0.18,
            delay: Math.min(i, 8) * 0.025,
            layout: { type: 'spring', stiffness: 300, damping: 31 },
          }}
        >
          <div className="relative">
            <Preview reel={r} open={open} />
            <Original reel={r} />
          </div>
          <Usernames reel={r} author={author} />
          <button
            className="card-caption"
            onClick={() => open(r)}
            title={r.reason ?? r.caption ?? undefined}
          >
            <span className="block text-xs">
              {r.published ? (
                <time dateTime={r.published}>Опубликовано {date(r.published)}</time>
              ) : (
                'Нет даты публикации'
              )}
            </span>
            {(r.reason || r.caption) && (
              <span className="block truncate mt-1" dir="auto">
                {r.reason ? 'Причина · ' + r.reason : r.caption}
              </span>
            )}
          </button>
        </motion.article>
      ))}
    </div>
  )
}

export function SortHead({
  active,
  asc,
  name,
  change,
}: {
  active: boolean
  asc: boolean
  name: string
  change: () => void
}) {
  return (
    <th scope="col" aria-sort={active ? (asc ? 'ascending' : 'descending') : 'none'}>
      <button onClick={change}>
        {name}
        {active && (asc ? <ArrowUp /> : <ArrowDown />)}
      </button>
    </th>
  )
}
type TableProps = Actions & {
  items: Reel[]
  sort: Sorting
  asc: boolean
  change: (key: Sorting) => void
}
export function ReelTable({ items, open, author, sort, asc, change }: TableProps) {
  const head = (key: Sorting, name: string) => (
    <SortHead key={key} name={name} change={() => change(key)} active={sort === key} asc={asc} />
  )
  return (
    <div className="table-box" role="region" aria-label="Таблица роликов" tabIndex={0}>
      <table>
        <thead>
          <tr>
            <th>Reel</th>
            {head('author', 'Автор')}
            {fields.map((k) => head(k, names[k]))}
            <th>Оценка</th>
            {head('collected', 'Собран')}
            {head('published', 'Опубликован')}
            <th>Ссылка</th>
          </tr>
        </thead>
        <tbody>
          {items.map((r) => (
            <tr key={r.code}>
              <td>
                <Preview reel={r} open={open} small />
              </td>
              <td>
                <Usernames reel={r} author={author} />
                <button className="cell-caption" onClick={() => open(r)} dir="auto">
                  {r.caption || 'Карточка Reel'}
                </button>
              </td>
              {fields.map((k) => (
                <td
                  className={r.metrics[k] ? 'figures' : 'muted'}
                  key={k}
                  title={date(r.metrics[k]?.at ?? null, true)}
                >
                  {metric(r.metrics[k])}
                </td>
              ))}
              <td>
                <Badge reel={r} />
                {r.reason && <p className="reason">{r.reason}</p>}
              </td>
              <td>{date(r.collected)}</td>
              <td>{date(r.published)}</td>
              <td>
                <Original reel={r} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
