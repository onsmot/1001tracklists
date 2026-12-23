import { useState } from 'react';

export const ALLOWED_PAGE_SIZES = [10, 25, 50, 100];

export function usePageSize(storageKey: string, defaultSize = 25): [number, (nextSize: number) => void] {
  const [pageSize, setPageSize] = useState<number>(() => {
    try {
      const saved = Number(window.localStorage.getItem(storageKey));
      if (ALLOWED_PAGE_SIZES.includes(saved)) return saved;
    } catch {
      // ignore storage errors
    }
    return defaultSize;
  });

  const updatePageSize = (nextSize: number) => {
    setPageSize(nextSize);
    try {
      window.localStorage.setItem(storageKey, String(nextSize));
    } catch {
      // ignore storage errors
    }
  };

  return [pageSize, updatePageSize];
}
