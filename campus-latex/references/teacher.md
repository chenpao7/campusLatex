# Teacher: Open the student's existing project

**Do not extract or run the installer.** You do not need Docker, a LaTeX toolchain, or administrator access. The student must have already set up the server and shared the project with your individual application account.

1. Ask the student for the project name or authorized project link, your account invitation, and the agreed way to connect. The teacher should open their own account activation link privately and set their own password. Do not ask for a shared student account, root account, password or private key.
2. If the student provides a secure browser address, use it as directed. The default Campus LaTeX setup is loopback-only: if the project URL starts with `http://127.0.0.1:18445/`, the teacher must first open a local SSH tunnel on the **teacher's own computer**. Use the teacher's own authorized non-root SSH account with forwarding permission and confirm the host fingerprint with the administrator on first use. For the default local and remote ports:

   ```bash
   ssh -NT -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:18445:127.0.0.1:18443 -p PORT USER@HOST
   ```

   Keep the terminal open. If port 18445 is occupied, do not kill another process or change server settings. Ask the student/admin for an agreed connection method; this release's login and activation are configured for the default local address.
3. Sign in through the approved connection, then open the shared project or find it in **Projects**. Open the PDF preview or inspect the files your permissions allow. For viewing only, leave the project unchanged; editing or commenting requires both permission and a request from the teacher.
4. If the page cannot load, check that the tunnel is open. If login works but the project is not visible, ask the student to confirm which application account was invited and what permission it was granted. Do not redeploy, change server configuration, broaden permissions, or substitute a public link.

If the teacher only needs the current PDF and interactive access is unavailable, the simplest fallback is to ask the student to send an authorized PDF export.
