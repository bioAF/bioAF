import { api, ApiError, type SignedUploadOptions, type StorageSessionStart } from "./api";
const BASE = "/api/lab-knowledge";

/** The browser document upload contract this page speaks (typed provider descriptor + declared size). */
const DOCUMENT_UPLOAD_CONTRACT = 2;

interface DocumentUploadStatus {
  upload_token: string;
  reference: string;
  stage: string;
}

const documentUpload = (token: string) => `${BASE}/documents/uploads/${encodeURIComponent(token)}`;

// Send a document straight to storage through the same provider session as data files (a GCS
// resumable session in chunks, or S3 parts each to its own signed link), then have bioAF confirm
// storage holds the whole document. Returns the token the create/version endpoints file. A storage
// reply that ends the sending early is not success: bioAF's confirmation decides.
export async function uploadDocumentFile(
  file: File,
  options: Pick<SignedUploadOptions, "signal" | "onProgress" | "chunkSize" | "onConfirming"> = {},
): Promise<string> {
  if (file.size === 0) {
    throw new Error("This file is empty. Choose a document that has content.");
  }
  const status = await api.uploadToSession<DocumentUploadStatus>(
    file,
    {
      initiatePath: `${BASE}/documents/upload-url`,
      initiateBody: {
        file_name: file.name,
        mime_type: file.type || null,
        size_bytes: file.size,
        contract_version: DOCUMENT_UPLOAD_CONTRACT,
      },
      idOf: (answer: StorageSessionStart) => String(answer.upload_token),
      partsPath: (token) => `${documentUpload(token)}/parts`,
      completePath: (token) => `${documentUpload(token)}/complete`,
      completeBody: (_token, parts) => (parts ? { parts } : {}),
      cancelPath: (token) => `${documentUpload(token)}/cancel`,
    },
    options,
  );
  return status.upload_token;
}

export interface LabDocumentNote {
  id: number;
  body: string;
  user: { id: number; name: string | null; email: string } | null;
  created_at: string;
  deleted: boolean;
}

// The content endpoint requires the Authorization header, so a plain <a href>
// would 401. Route the bytes through the API client and hand the resulting
// blob to the inline viewer, mirroring fetchPaperPdfBlob for literature papers.
export async function fetchLabDocumentBlob(
  documentId: number,
  version?: number,
  options: { signal?: AbortSignal } = {},
): Promise<Blob> {
  const q = version ? `?version=${version}` : "";
  try {
    const { blob } = await api.blob(`${BASE}/documents/${documentId}/content${q}`, options);
    return blob;
  } catch (error) {
    if (!(error instanceof ApiError) || error.code === "maintenance") throw error;
    throw new Error(error.status === 404 ? "Document not found." : "Could not load the document.");
  }
}

export const labDocuments = {
  listNotes: (documentId: number) =>
    api.get<LabDocumentNote[]>(`${BASE}/documents/${documentId}/notes`),
  addNote: (documentId: number, body: string) =>
    api.post<LabDocumentNote>(`${BASE}/documents/${documentId}/notes`, { body }),
  deleteNote: (documentId: number, noteId: number) =>
    api.delete(`${BASE}/documents/${documentId}/notes/${noteId}`),
};
