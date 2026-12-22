import { useCallback, useEffect, useRef, useState } from 'react';

export interface ToastMessage {
  text: string;
  isError?: boolean;
}

export function useToast(durationMs = 4000) {
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const clearToast = useCallback(() => {
    if (timerRef.current) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    setToast(null);
  }, []);

  const showToast = useCallback(
    (text: string, isError = false) => {
      if (timerRef.current) {
        clearTimeout(timerRef.current);
      }
      setToast({ text, isError });
      timerRef.current = setTimeout(() => {
        setToast((prev) => (prev?.text === text ? null : prev));
        timerRef.current = null;
      }, durationMs);
    },
    [durationMs],
  );

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  return { toast, showToast, clearToast };
}
