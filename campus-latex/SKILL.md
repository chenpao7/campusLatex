---
name: campus-latex
description: Open a student's existing Campus LaTeX project as a teacher, or deploy a new private Overleaf CEP instance without Docker as a student. Select the role before using any installer or SSH command.
---

# Campus LaTeX

## Required first step: ask the user's role

At the start of every new Campus LaTeX workflow, ask this question before opening either guide, requesting connection details, or taking any action. Do not infer the role from the prompt, the account name, or the presence of a server or project link.

> 你这次的身份是？
> 1. 老师：查看学生已分享的论文
> 2. 学生：自己搭建并分享论文项目

If the interface supports choices, show both options. Wait for an explicit answer. If unclear, ask again briefly; do not connect or run installation steps until one role is confirmed. Once confirmed for this workflow, do not repeat the question unless the user changes roles. Choosing the student role is not itself authorization to install.

| Role | Entry point |
| --- | --- |
| Teacher: open an existing student project, view the PDF or review the source | [Teacher guide](references/teacher.md). No installation, sudo or server changes. |
| Student: deploy a private instance, create a project, and grant the teacher access | [Student guide](references/student.md). Confirm the authorized server and privileged changes first. |

Open just the guide for the selected role. Do not expose project URLs, activation links, passwords or SSH credentials in shared chat or logs.
