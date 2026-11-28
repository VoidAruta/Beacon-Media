import { useEffect, useState } from 'react';
import { Film } from 'lucide-react';

interface PosterImageProps {
  src?: string | null;
  alt: string;
  className?: string;
  fallbackLabel?: string;
}

export function PosterImage({ src, alt, className = '', fallbackLabel }: PosterImageProps) {
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [src]);

  if (!src || failed) {
    return (
      <div
        className={`flex flex-col items-center justify-center bg-gradient-to-br from-[#1C212B] via-[#151922] to-[#0F1115] text-slate-400 select-none ${className}`}
        aria-label={alt}
      >
        <Film className="w-7 h-7 opacity-40 mb-2" aria-hidden="true" />
        <span className="px-3 text-center text-xs font-medium text-slate-300/80 line-clamp-2">
          {fallbackLabel || alt}
        </span>
      </div>
    );
  }

  return (
    <img
      src={src}
      alt={alt}
      loading="lazy"
      decoding="async"
      referrerPolicy="no-referrer"
      onError={() => setFailed(true)}
      className={`object-cover bg-[#181C23] ${className}`}
    />
  );
}
