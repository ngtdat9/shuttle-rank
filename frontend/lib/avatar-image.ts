/** Browser-side avatar preparation: square center-crop, 256x256, WebP (JPEG fallback). */
export const AVATAR_SIZE = 256;
export const AVATAR_MAX_BYTES = 256 * 1024;
const MAX_INPUT_BYTES = 15 * 1024 * 1024;
const QUALITIES = [0.85, 0.7, 0.55, 0.4];

export class AvatarImageError extends Error {}

type Drawable = { source: CanvasImageSource; width: number; height: number; close?: () => void };

async function decode(file: File): Promise<Drawable> {
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
      return { source: bitmap, width: bitmap.width, height: bitmap.height, close: () => bitmap.close() };
    } catch {
      // fall through to HTMLImageElement
    }
  }
  const url = URL.createObjectURL(file);
  try {
    const img = new Image();
    img.decoding = "async";
    img.src = url;
    await img.decode();
    return { source: img, width: img.naturalWidth, height: img.naturalHeight };
  } catch {
    throw new AvatarImageError("That image couldn't be read. Try a JPEG, PNG, or WebP photo.");
  } finally {
    URL.revokeObjectURL(url);
  }
}

function toBlob(canvas: HTMLCanvasElement, type: string, quality: number): Promise<Blob | null> {
  return new Promise((resolve) => canvas.toBlob(resolve, type, quality));
}

export async function prepareAvatar(file: File): Promise<Blob> {
  if (!file.type.startsWith("image/")) {
    throw new AvatarImageError("Choose an image file.");
  }
  if (file.size > MAX_INPUT_BYTES) {
    throw new AvatarImageError("That image is too large. Choose one under 15 MB.");
  }
  const image = await decode(file);
  try {
    if (!image.width || !image.height) {
      throw new AvatarImageError("That image couldn't be read.");
    }
    const side = Math.min(image.width, image.height);
    const sx = (image.width - side) / 2;
    const sy = (image.height - side) / 2;
    const canvas = document.createElement("canvas");
    canvas.width = AVATAR_SIZE;
    canvas.height = AVATAR_SIZE;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new AvatarImageError("Your browser can't process images.");
    ctx.drawImage(image.source, sx, sy, side, side, 0, 0, AVATAR_SIZE, AVATAR_SIZE);

    let type = "image/webp";
    let blob = await toBlob(canvas, type, QUALITIES[0]!);
    if (!blob || blob.type !== "image/webp") {
      type = "image/jpeg";
      blob = await toBlob(canvas, type, QUALITIES[0]!);
    }
    for (const quality of QUALITIES.slice(1)) {
      if (blob && blob.size <= AVATAR_MAX_BYTES) break;
      blob = await toBlob(canvas, type, quality);
    }
    if (!blob || blob.size > AVATAR_MAX_BYTES) {
      throw new AvatarImageError("That image couldn't be shrunk enough. Try a different photo.");
    }
    return blob;
  } finally {
    image.close?.();
  }
}
