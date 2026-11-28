import { FormEvent, useState } from 'react';
import { Lock } from 'lucide-react';
import { api, ApiClientError } from '../lib/api';

interface PinGateProps {
  onAuthenticated: () => void;
}

export function PinGate({ onAuthenticated }: PinGateProps) {
  const [pin, setPin] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!pin.trim()) {
      setError('Введите PIN-код');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.loginWithPin(pin.trim());
      if (res.authenticated) {
        onAuthenticated();
      }
    } catch (err) {
      if (err instanceof ApiClientError) {
        setError(err.message);
      } else {
        setError('Не удалось проверить PIN-код');
      }
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="min-h-screen bg-[#0F1115] text-[#F3F5F9] flex items-center justify-center p-4">
      <div className="w-full max-w-sm bg-[#181C23] border border-white/[0.08] rounded-2xl p-6">
        <div className="w-11 h-11 rounded-xl bg-[#E8A838]/12 text-[#E8A838] flex items-center justify-center mb-5">
          <Lock className="w-5 h-5" aria-hidden="true" />
        </div>
        <h1 className="text-xl font-semibold tracking-tight text-white">Beacon Media</h1>
        <p className="text-sm text-slate-400 mt-1.5 leading-relaxed">
          Введите PIN-код куратора для доступа к пульту управления и домашнему кинотеатру.
        </p>

        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          <div>
            <label htmlFor="curator-pin-input" className="block text-xs font-medium text-slate-300 mb-1.5">
              PIN-код
            </label>
            <input
              id="curator-pin-input"
              type="password"
              inputMode="numeric"
              autoComplete="current-password"
              value={pin}
              onChange={(e) => setPin(e.target.value)}
              placeholder="••••"
              className="w-full h-12 px-4 rounded-xl bg-[#0F1115] border border-white/10 text-white font-mono text-lg tracking-widest placeholder:text-slate-600 focus:outline-none focus:border-[#E8A838]"
              autoFocus
            />
          </div>

          {error && (
            <p role="alert" className="text-sm text-red-400">
              {error}
            </p>
          )}

          <button
            type="submit"
            disabled={submitting}
            className="w-full h-12 rounded-xl bg-[#E8A838] hover:bg-[#F2B84B] disabled:opacity-50 text-[#0F1115] font-semibold text-sm transition-colors cursor-pointer"
          >
            {submitting ? 'Проверка...' : 'Войти'}
          </button>
        </form>
      </div>
    </div>
  );
}
