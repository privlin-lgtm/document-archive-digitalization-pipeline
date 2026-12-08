import { useEffect, useState } from "react";
import { api } from "../api/client";

interface ImageResult {
  key: string;
  imageUrl: string | null;
  error: Error | null;
}

/**
 * Fetches the document image as an authenticated blob and exposes it as an
 * object URL (see api.getDocumentImageUrl for why — <img src> can't send
 * an Authorization header). Revokes the previous URL on change/unmount so
 * blob URLs don't leak.
 *
 * Each result is stored with the request it answers. Loading, and the
 * clearing of a previous image or error, are derived during render by
 * comparing that key with the current request, so the effect never has to
 * reset state synchronously when the document or page changes.
 */
export function useDocumentImage(documentId: string | undefined, annotate: boolean, page = 1) {
  const [result, setResult] = useState<ImageResult | null>(null);
  const requestKey = documentId ? `${documentId}|${annotate}|${page}` : null;

  useEffect(() => {
    if (!documentId || requestKey === null) {
      return;
    }
    let cancelled = false;
    let objectUrl: string | null = null;

    api
      .getDocumentImageUrl(documentId, annotate, page)
      .then((url) => {
        if (cancelled) {
          URL.revokeObjectURL(url);
          return;
        }
        objectUrl = url;
        setResult({ key: requestKey, imageUrl: url, error: null });
      })
      .catch((err: Error) => {
        if (!cancelled) setResult({ key: requestKey, imageUrl: null, error: err });
      });

    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [documentId, annotate, page, requestKey]);

  const current = result !== null && result.key === requestKey ? result : null;
  return {
    imageUrl: current?.imageUrl ?? null,
    error: current?.error ?? null,
    isLoading: requestKey !== null && current === null,
  };
}
