import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import {
  ArrowUpRight,
  CheckCircle,
  CircleDashed,
  VideoCameraSlash,
  MinusCircle,
  Question,
  X,
  XCircle,
} from '@phosphor-icons/react'
import { authorUrl, labels, mediaUrl, ratingOf, reelUrl, type Rating, type Reel } from './data'

export const Titles = createContext(labels())
export const ratingIcons = { yes: CheckCircle, no: XCircle, unsure: Question, unrated: CircleDashed }

export function RatingMark({ kind }: { kind: Rating }) {
  const Icon = ratingIcons[kind]
  return (
    <Icon className={'tone-' + kind} weight={kind === 'unrated' ? 'bold' : 'fill'} aria-hidden="true" />
  )
}
export function Badge({ reel }: { reel: Reel }) {
  const kind = ratingOf(reel)
  const title = useContext(Titles)
  return (
    <span className="badge" title={reel.reason ?? title[kind]}>
      <RatingMark kind={kind} />
      {title[kind]}
    </span>
  )
}
export function Original({ reel, full = false }: { reel: Reel; full?: boolean }) {
  return (
    <a
      className={full ? 'primary' : 'external'}
      href={reelUrl(reel)}
      target="_blank"
      rel="noreferrer"
      title="Открыть в Instagram"
      aria-label="Открыть в Instagram"
    >
      {full && 'Открыть в Instagram'}
      <ArrowUpRight weight="bold" />
    </a>
  )
}
export function Profiles({ reel }: { reel: Reel }) {
  if (!reel.authors.length) return <span className="muted">Автор неизвестен</span>
  return (
    <div className="flex flex-wrap gap-x-3 gap-y-1">
      {reel.authors.map((a) => (
        <a key={a} className="profile" href={authorUrl(a)} target="_blank" rel="noreferrer">
          @{a}
          <ArrowUpRight />
        </a>
      ))}
    </div>
  )
}
export function Poster({ reel }: { reel: Reel }) {
  const [failed, setFailed] = useState(false)
  const [useFrame, fallback] = useState(false)
  if (reel.video && !useFrame)
    return (
      <img
        loading="lazy"
        decoding="async"
        alt=""
        className="poster"
        src={mediaUrl(reel) + '?poster=true'}
        onError={() => fallback(true)}
      />
    )
  if (!reel.poster || failed)
    return (
      <div className="no-preview">
        <VideoCameraSlash size={26} />
        <span>Нет кадра</span>
      </div>
    )
  return (
    <img
      loading="lazy"
      decoding="async"
      alt=""
      className="poster"
      src={mediaUrl(reel, reel.poster)}
      onError={() => setFailed(true)}
    />
  )
}
export function Modal({
  title,
  close,
  children,
  variant = 'small',
}: {
  title: string
  close: () => void
  children: ReactNode
  variant?: string
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return (
    <dialog
      className={variant}
      ref={ref}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget) close()
      }}
    >
      <div className="dialog-inside">
        {variant === 'small' && (
          <header className="flex items-center justify-between gap-6">
            <h2>{title}</h2>
            <Close onClick={close} />
          </header>
        )}
        {children}
      </div>
    </dialog>
  )
}
export function Close({ onClick }: { onClick: () => void }) {
  return (
    <button aria-label="Закрыть" title="Закрыть · Esc" className="icon-btn" onClick={onClick}>
      <X size={19} />
    </button>
  )
}
export function Empty({ title, hint, action }: { title: string; hint: string; action?: ReactNode }) {
  return (
    <section className="empty">
      <MinusCircle className="muted" size={40} />
      <h2>{title}</h2>
      <p>{hint}</p>
      {action}
    </section>
  )
}
