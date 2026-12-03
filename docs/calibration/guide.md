# Scoring guide for judges

Thank you for helping. You will score about 20 answers from mock product manager interviews. Each one is the answer to one interview question, sometimes with a short follow-up from the interviewer. Your scores show whether an AI grader scores answers the way people do, so there are no right answers: score what you see.

**What you need:** `answers.md` (or `answers.csv`, same content) to read, and your own score sheet `scores_judgeN.csv` to fill. It takes about 45 to 60 minutes.

## How to score

- Give each answer five scores from 1 to 5, whole numbers only. 2 and 4 are fine when an answer sits between two descriptions below.
- Score each answer on its own. Do not compare it with the others, and do not try to spread your scores out.
- Length is not quality. A short answer that is clear and specific can get a 5. A long answer that wanders gets less.
- Score the candidate's words only. The interviewer lines are there for context.
- Do not discuss the answers with the other judges until you have sent your sheet.

## The five dimensions

| | 1 | 3 | 5 |
| --- | --- | --- | --- |
| **structure**: is it easy to follow? | No clear order, jumps around | Some order, but you have to work to follow it | A clear shape (like situation, action, result, or a simple framework) that is easy to follow |
| **depth**: is there real thinking? | Generic statements anyone could say | Some real reasoning, thin on why or on trade-offs | Clear reasoning, trade-offs weighed, insight beyond the obvious |
| **impact**: numbers and results | No result and no numbers | A result is named but not measured, or numbers without what they changed | Concrete numbers or evidence, and what changed because of the work |
| **ownership**: their own role | All "we" or "the team", their own part is unclear | Some "I", but the key decision is not clearly theirs | Clear about what they personally did and decided |
| **communication**: how it is said | Hard to follow, filler, unclear words | Understandable, but wordy or vague in places | Plain, concise and easy to follow |

For questions about a design or a metric, "impact" means how they would measure success or what evidence they would look at, and "ownership" means whether they take clear positions and make decisions ("I would pick X because...") rather than listing options.

## A short example

> **Question:** Tell me about a time you improved a process.
> **Candidate:** We had slow onboarding, so we redid the welcome emails and it got better. Everyone on the team helped.

Scores: structure 2 (a problem and a fix, nothing more), depth 1 (no reason why the emails were the problem), impact 1 ("it got better" with no evidence), ownership 1 (only "we"), communication 3 (clear but vague). A stronger version would say what the candidate personally changed and why, and what number moved.

## Filling the sheet

1. Open your `scores_judgeN.csv` in Excel or Google Sheets.
2. Write your first name in the `judge_name` column on the first row (once is enough).
3. For every answer id, fill `structure`, `depth`, `impact`, `ownership` and `communication` with a number from 1 to 5. `note` is optional: a few words on anything unusual.
4. Leave the header row and the answer ids as they are.
5. Save it as CSV (in Google Sheets: File, Download, Comma-separated values) and send it back.

If you skip an answer, leave all five of its scores empty. A half-filled row cannot be imported.
