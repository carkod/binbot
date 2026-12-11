export interface StandardResponse<T = any> {
  data: T;
  message: string;
  error: number;
}
