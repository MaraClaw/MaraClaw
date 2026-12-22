export type ImageSize = { readonly width: number; readonly height: number }

/**
 * Zoom 1 frames the largest square the image holds. `x` and `y` place the square in the room left around it,
 * in percent: 0 is the left or top edge, 100 the right or bottom one.
 */
export type AvatarCrop = { readonly zoom: number; readonly x: number; readonly y: number }

export const CENTERED_CROP: AvatarCrop = { zoom: 1, x: 50, y: 50 }
export const MAX_CROP_ZOOM = 4

/** The square of the image, in its own pixels, that the crop frames. */
export function cropSquare(image: ImageSize, crop: AvatarCrop): { readonly left: number; readonly top: number; readonly side: number } {
  const side = Math.min(image.width, image.height) / crop.zoom
  return { left: (image.width - side) * crop.x / 100, top: (image.height - side) * crop.y / 100, side }
}

/** The crop after the image was dragged by `moved`, a fraction of the frame's side per axis. It never leaves the image. */
export function dragCrop(image: ImageSize, crop: AvatarCrop, moved: { readonly x: number; readonly y: number }): AvatarCrop {
  const { side } = cropSquare(image, crop)
  const shift = (position: number, length: number, fraction: number) => {
    const room = length - side
    return room > 0 ? Math.min(100, Math.max(0, position - fraction * side / room * 100)) : position
  }
  return { zoom: crop.zoom, x: shift(crop.x, image.width, moved.x), y: shift(crop.y, image.height, moved.y) }
}
