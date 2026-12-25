// Command k6 is the unchanged load generator, built here so that its libraries can take security fixes before its next release.
package main

import "go.k6.io/k6/v2/cmd"

func main() { cmd.Execute() }
