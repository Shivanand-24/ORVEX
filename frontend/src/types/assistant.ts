export type MessageRole = "user" | "assistant";

export type AssistantCitation = {
  chunk_id: string;
  document_id: string;
  document_name: string;
  source_id: string;
  source_name: string;
  score: number;
  snippet: string;
};

export type AssistantMessage = {
  id: string;
  role: MessageRole;
  content: string;
  createdAt: string;
  tokensUsed?: number;
  latencyMs?: number;
  citations?: AssistantCitation[];
};

export type Conversation = {
  id: string;
  title: string;
  messages: AssistantMessage[];
  createdAt: string;
  updatedAt: string;
};
