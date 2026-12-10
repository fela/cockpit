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
  // A $'...' string runs past an escaped \' and keeps its spaces.
  "printf '<%s>\\n' $'it\\'s  here;' | cat; printf 'tail\\n'",
  "printf '<%s>\\n' $\\\n'it\\'s  here;'; printf 'tail\\n'",
  "printf '<%s>\\n' $(printf '%s' $'it\\')  here;'); printf 'tail\\n'",
  // A case pattern's ) closes neither a ( ) group nor a $( ).
  "( case x in x) printf 'x\\n';; esac ); printf 'tail\\n'",
  "( printf 'a\\n'; case x in (x) printf 'x\\n';; esac ); printf 'tail\\n'",
  "( case x in y|x) printf 'x\\n';; esac ); printf 'tail\\n'",
  "( case x in (y) :;; (x) printf 'x\\n';; esac ); printf 'tail\\n'",
  "( case x in x) echo esac;; y) printf 'y\\n';; esac ); printf 'tail\\n'",
  "( case x in x) : && case y in y) printf 'hit\\n';; esac;; z) :;; esac ); printf 'tail\\n'",
  "( case x in y) :;; # next branch\n(x) printf 'hit\\n';; esac ); printf 'tail\\n'",
  "shopt -s extglob\ncase auto in +([0-9])|auto) printf 'hit\\n';; esac; printf 'tail\\n'",
  "shopt -s extglob\ncase auto in @(a(b)|c)|auto) printf 'hit\\n';; esac; printf 'tail\\n'",
  "case x in(x) : && case y in y) printf 'hit\\n';; esac;; (z) :;; esac; printf 'tail\\n'",
  "printf '<%s>\\n' \"$(case y in x) : ${V:-a&esac b};; y) printf '%s' \") A;  B\";; esac)\"",
  "printf '<%s>\\n' \"$(case y in x) : ${V:-a;esac b};; y) printf '%s' \") A;  B\";; esac)\"",
  "printf '<%s>\\n' $(case x in a) printf a;; x) printf '%s' \"x;  y\";; esac) | cat; printf 'tail\\n'",
  "printf '<%s>\\n' $(for f in a b; do case $f in a) printf A;; esac; done); printf 'tail\\n'",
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

// A $( ) holding a case is one coloured part, also when a branch prints the word esac.
for (const substitution of ["$(case $x in a) echo A;; *) echo B;; esac)", "$(case $x in a) echo esac;; *) echo B;; esac)"]) {
  assert.deepEqual(lines(`echo ${substitution} | cat`).map(line => line.tokens.map(token => token.text).join("")), [`echo ${substitution} |`, "cat"]);
  assert.deepEqual(lines(`echo ${substitution}`)[0].tokens[2], { kind: "variable", text: substitution });
}
console.log(`${commands.length} shell continuation and expansion commands preserve their output`);
