import { useEffect, useState } from 'react';
import { Film } from 'lucide-react';
import { getProxiedPosterUrl } from '../lib/api';

interface PosterImageProps {
  src?: string | null;
  alt: string;
  className?: string;
  fallbackLabel?: string;
  size?: 'w342' | 'w500' | 'w780' | 'original';
}

export function PosterImage({
  src,
  alt,
  className = '',
  fallbackLabel,
  size = 'w342',
}: PosterImageProps) {
  const proxiedSrc = getProxiedPosterUrl(src, size);
  const [stage, setStage] = useState<'proxy' | 'direct' | 'failed'>('proxy');

  useEffect(() => {
    setStage('proxy');
  }, [src, size]);

  const effectiveSrc =
    stage === 'proxy' ? proxiedSrc : stage === 'direct' ? src || null : null;

  if (!effectiveSrc || stage === 'failed') {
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
      src={effectiveSrc}
      alt={alt}
      loading="lazy"
      decoding="async"
      referrerPolicy="no-referrer"
      onError={() => {
        if (stage === 'proxy' && src && proxiedSrc && proxiedSrc !== src) {
          setStage('direct');
        } else {
          setStage('failed');
        }
      }}
      className={`object-cover bg-[#181C23] ${className}`}
    />
  );
}
