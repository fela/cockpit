"use strict";
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { lines } = require("../../src/cockpit/static/shell.js");
const format = command => lines(command).map(line => line.indent + line.tokens.map(token => token.text).join("")).join("\n");
const execute = command => execFileSync("bash", ["-c", command], { encoding: "utf8", env: { VERSION: "17" } });
const commands = [
  'printf "<%s>\\n" "prefix"\\\n#suffix',
  'printf "<%s>\\n" "release-"\\\n"$VERSION"',
  'printf "<%s>\\n" $VERSION\\\n"-suffix"',
  'printf "<%s>\\n" \'single\'\\\n\'quote\'',
  'printf "<%s>\\n" plain\\\nword',
  'printf "<%s>\\n" "first"\\\n "second"',
  'printf "<%s>\\n" \\\n  "first" "second"',
  '{ printf "<%s>\\n" "prefix"\\\n"$VERSION"; }',
  'printf "<%s>\\n" $\\\n{V:-a|b}',
  '{ printf "<%s>\\n" pre$\\\n\\\n{V:-${VERSION}|b}post; }',
  "printf '<%s>\\n' ${V:-$\\\n{W:-x}a|b}",
  "printf '<%s>\\n' ${A:-${B}x|y}",
  "printf '<%s>\\n' ${A:-${B}x;y}",
  "printf '<%s>\\n' ${A:-${B:-${VERSION}|b}|c}; printf 'tail\\n'",
  "printf '<%s>\\n' ${A:-left\\}|b}; printf 'tail\\n'",
  "printf '<%s>\\n' ${A:-'${quoted}'|${B:-\"}\"}}; printf 'tail\\n'",
  "printf '<%s>\\n' ${A:-$(# ) } |\nprintf x)|c}; printf 'tail\\n'",
  // Quoted defaults keep the formatted view.
  "printf '<%s>\\n' ${DIR:-\"tmp\"} && printf 'tail\\n'",
  "printf '<%s>\\n' ${NODIR:-\"$VERSION dir\"}; printf 'tail\\n'",
  "printf '<%s>\\n' ${T:-'local build'}; printf 'tail\\n'",
  "printf '<%s>\\n' ${T:-\"a  b; c\"}x | cat; printf 'tail\\n'",
  "printf '<%s>\\n' ${A:-\"}\"}  ${B:-'}'}; printf 'tail\\n'",
  "printf '<%s>\\n' ${A:-`echo '}'`}; printf 'tail\\n'",
];
for (const command of commands) assert.equal(execute(format(command)), execute(command), JSON.stringify(command));

const nested = "printf '<%s>\\n' ${A:-${B}x|y}";
assert.equal(format(nested + "; printf 'tail'"), nested + "\nprintf 'tail'");
const unbalanced = "printf 'first'; printf '<%s>\\n' ${A:-${B}x|y";
assert.equal(format(unbalanced), unbalanced);
const unclosed = "printf 'first'; printf '<%s>\\n' ${A:-\"x}; printf tail";
assert.equal(format(unclosed), unclosed);
// Quotes whose end this formatter can't be sure of leave the command as written.
for (const uncertain of [
  "printf 'first'; printf '<%s>\\n' ${A:-\"${B:-\"};ready\"}\"}; printf 'tail\\n'",
  "printf 'first'; printf '<%s>\\n' ${A:-\"$\\\n{B:-\"};ready\"}\"}; printf 'tail\\n'",
  "printf 'first'; printf '<%s>\\n' ${A:-$'a\\'};b'}; printf 'tail\\n'",
]) {
  assert.equal(format(uncertain), uncertain);
  assert.equal(execute(format(uncertain)), execute(uncertain));
}

// A quoted default is one coloured variable, and the command still breaks after && and ;.
const quoted = lines('cd ${DIR:-"tmp"} && ls -la; echo done');
assert.deepEqual(quoted.map(line => line.tokens.map(token => token.text).join("")), ['cd ${DIR:-"tmp"} &&', "ls -la", "echo done"]);
assert.deepEqual(quoted[0].tokens[2], { kind: "variable", text: '${DIR:-"tmp"}' });
console.log(`${commands.length} shell continuation and expansion commands preserve their output`);
