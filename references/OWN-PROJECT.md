# Measuring the developer's own project

`lab.py --target lab-target.json` measures a service through one file in the root of its repository. The file describes
how the service is already built, started and called. All fields are explained at the top of `scripts/targetfile.py`;
`examples/spring-petclinic/lab-target.json` is a complete example.

## Before you propose the file

- **Start command.** Find how the service starts today: the image definition, start scripts, the deployment files if
  they are there. Carry over every JVM option, profile, argument and variable into `launch`. If you leave one out or
  change a value, say which and why: a missing profile can mean another database or another configuration. A plain
  `java -jar` needs no `launch`. For a secret write `${NAME}` as the value and ask the developer to set that variable in
  their shell; do not ask for the value.
- **Data.** The application connects with its own configuration, and `lab.py` neither manages nor resets its data. Say
  what a local start would connect to and where it would write, also outside the repository. Each start finds the data
  the one before it left: an application that creates its schema does so in the first start on an empty database only.
- **Readiness and first request.** `ready` must answer 200 once the service can take traffic, `first_request` must
  answer 200 itself (a redirect to a login page does not count).
- **Requests.** Only needed for load and for a cache trained with load; leave them out for startup alone. A request
  that can change data must say `"write": true`; the developer decides whether it may be sent.
- **Login.** `"headers": {"Authorization": "Bearer ${NAME}"}` takes the value from the environment variable NAME. Ask
  the developer to set it in their shell; do not ask for the value.

Show the developer the file before you write it. It needs no commit.

## What the dry run cannot tell

It builds and starts nothing, so a wrong build command, output pattern or path shows up only in the real run. Of the
jars that match `output`, `-plain.jar`, `-sources.jar` and `-javadoc.jar` are ignored.
