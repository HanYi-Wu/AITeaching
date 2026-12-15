import { expect, it, vi } from "vitest";
import { saveStudentAnswers } from "../paperApi";
import { platformRequest } from "../platformRequest";

vi.mock("../platformRequest", () => ({platformRequest: vi.fn()}));

it("sends the original image bytes in a versioned request and keeps legacy JSON compatible", async () => {
  const answer = {question_id: "q", answer: "步骤", images: [
    {name: "步骤1.png", mime_type: "image/png", data_url: "data:image/png;base64,YQ=="},
    {name: "步骤2.png", mime_type: "image/png", data_url: "data:image/png;base64,YmM="},
  ]};
  await saveStudentAnswers("a", [answer], 0);
  const [url, options] = vi.mocked(platformRequest).mock.calls[0];
  expect(url).toBe("/api/student/attempts/a/answer-images");
  const body = options!.body as FormData;
  expect(body.get("base_revision")).toBe("0");
  expect(body.get("answer")).toBe("步骤");
  expect((body.getAll("files") as File[]).map(f => [f.name, f.size])).toEqual([["步骤1.png", 1], ["步骤2.png", 2]]);
  await saveStudentAnswers("a", [answer]);
  expect(vi.mocked(platformRequest).mock.calls[1][1]?.body).toBe(JSON.stringify({answers: [answer]}));
});
