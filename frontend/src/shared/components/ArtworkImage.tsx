import { Disc3 } from 'lucide-react';
import { useEffect, useState } from 'react';

interface ArtworkImageProps {
  src?: string;
  alt: string;
  className?: string;
}

export function resolveArtworkSrc(rawUrl?: string): string {
  return (rawUrl || '').trim();
}

export function ArtworkImage({ src, alt, className = 'w-14 h-14' }: ArtworkImageProps) {
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [src]);

  const trimmed = (src || '').trim();

  if (!trimmed || failed) {
    return (
      <div
        className={`${className} shrink-0 rounded-lg bg-slate-100 dark:bg-[#1A2130] border border-slate-200 dark:border-white/10 flex items-center justify-center text-slate-400 dark:text-slate-500 select-none`}
        aria-label={alt}
      >
        <Disc3 className="w-5 h-5" />
      </div>
    );
  }

  return (
    <img
      src={trimmed}
      alt={alt}
      referrerPolicy="no-referrer"
      onError={() => setFailed(true)}
      className={`${className} shrink-0 rounded-lg object-cover bg-slate-100 dark:bg-[#1A2130] border border-slate-200 dark:border-white/10`}
    />
  );
}
