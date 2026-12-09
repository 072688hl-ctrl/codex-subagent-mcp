const { execFileSync } = require("node:child_process");
const { readFile, mkdir, mkdtemp, writeFile, rename, rm, rmdir } = require("node:fs/promises");
const path = require("node:path");

async function build() {
  const dist = path.join(__dirname, "dist");
  await mkdir(dist, { recursive: true });
  const working = await mkdtemp(path.join(dist, ".build-"));
  const script = path.join(working, "monitor.js");
  const styles = path.join(working, "monitor.css");
  const output = path.join(working, "monitor.html");

  try {
    const esbuild = require.resolve("esbuild/bin/esbuild");
    const cli = process.platform === "win32" ? [process.execPath, esbuild] : [esbuild];
    const args = [...cli.slice(1), "src/monitor.mjs", "src/monitor.css", "--bundle", "--minify",
      "--format=iife", "--target=es2022", "--charset=utf8", "--log-level=warning", `--outdir=${working}`];
    execFileSync(cli[0], args, { cwd: __dirname, stdio: "inherit" });

    const [template, js, css] = await Promise.all([
      readFile(path.join(__dirname, "src/monitor.html"), "utf8"),
      readFile(script, "utf8"),
      readFile(styles, "utf8"),
    ]);
    const safeJs = js.replace(/<\/(script)/gi, "<\\/$1");
    const safeCss = css.replace(/<\/(style)/gi, "<\\/$1");
    const html = template
      .replace(/\r\n/g, "\n")
      .replace("/* MONITOR_CSS */", () => safeCss)
      .replace("/* MONITOR_JS */", () => safeJs);
    await writeFile(output, html);
    await rename(output, path.join(dist, "monitor.html"));
    console.log(`dist/monitor.html · ${(Buffer.byteLength(html) / 1024).toFixed(1)} KiB`);
  } finally {
    await Promise.all([script, styles, output].map((file) => rm(file, { force: true })));
    await rmdir(working);
  }
}

build().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
