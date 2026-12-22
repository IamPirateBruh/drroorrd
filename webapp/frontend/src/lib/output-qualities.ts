// The server validates the selection again before starting a render.
export function availableOutputQualities(height: number): number[] {
  return [1080, 720, 480].filter((quality) => quality <= height);
}
