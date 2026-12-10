import { requestClient } from '#/api/request';

const basePath = '/v1';

export interface VideoGenerateInput {
  modelId?: string;
  prompt: string;
  negativePrompt?: string;
  aspectRatio?: string;
  resolution?: string;
  durationSeconds?: number;
  inputImageFileIds?: string[];
}

export interface VideoTaskSubmission {
  taskId: string;
  jobId: string;
  status: string;
}

export interface VideoTaskDTO {
  id: string;
  status: string;
  progress: number;
  provider: string;
  model: string;
  resultFileId?: null | string;
  errorCode?: null | string;
  url?: null | string;
  createTime: number;
  finishTime?: null | number;
}

/** 视频生成只提交任务，结果通过 `getVideoTask` 轮询。 */
export function submitVideoGeneration(payload: VideoGenerateInput) {
  return requestClient.post<VideoTaskSubmission>(
    `${basePath}/video/generate`,
    payload,
  );
}

export function getVideoTask(taskId: string) {
  return requestClient.get<VideoTaskDTO>(`${basePath}/media/tasks/${taskId}`);
}