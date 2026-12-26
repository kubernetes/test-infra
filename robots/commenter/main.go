/*
Copyright 2017 The Kubernetes Authors.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

// Commenter provides a way to --query for issues and append a --comment to matches.
//
// The --token determines who interacts with github.
// By default commenter runs in dry mode, add --confirm to make it leave comments.
// The --updated, --include-closed, --ceiling options provide minor safeguards
// around leaving excessive comments.
//
// By default commenter does not check for duplicate comments (--dedupe=none).
// With --dedupe=any it skips issues that already have an identical comment,
// even if the --query text filter fails to exclude them (GitHub search does not
// reliably match free-text phrases inside existing comments).
// With --dedupe=latest it only skips issues whose most recent comment is
// identical, so an issue that was reopened and went through a lifecycle again
// can be commented on a second time. Skipped issues do not count towards --ceiling.
//
// By default --updated relies on GitHub's updated timestamp, which any activity
// bumps, including comments from bots such as CI failure reports. With
// --ignore-activity-from, a pull request is instead only considered inactive if
// it has no comments, reviews (including replies in review threads), commits,
// reopens or label removals within --updated by anyone not in the list. Pull
// requests that are still active by that measure are skipped and do not count
// towards --ceiling. It only supports pull requests for now, so --query must
// contain is:pr. As the search can then no longer filter on --updated, and
// GitHub returns at most 1000 search results, --query should be narrow, e.g. a
// single repo.
package main

import (
	"bytes"
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"math/rand"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"text/template"
	"time"

	githubql "github.com/shurcooL/githubv4"

	"k8s.io/apimachinery/pkg/util/sets"
	"sigs.k8s.io/prow/pkg/config/secret"
	"sigs.k8s.io/prow/pkg/flagutil"
	"sigs.k8s.io/prow/pkg/github"
)

const (
	templateHelp = `--comment is a golang text/template if set.
	Valid placeholders:
		.Org - github org
		.Repo - github repo
		.Number - issue number
	Advanced (see kubernetes/test-infra/prow/github/types.go):
		.Issue.User.Login - github account
		.Issue.Title
		.Issue.State
		.Issue.HTMLURL
		.Issue.Assignees - list of assigned .Users
		.Issue.Labels - list of applied labels (.Name)
`
)

const (
	dedupeNone   = "none"
	dedupeLatest = "latest"
	dedupeAny    = "any"
)

// activityBatchSize is how many pull requests are looked up per GraphQL query.
// GitHub accepts up to 100 IDs in nodes(ids:), but fewer keep the query well
// within GitHub's GraphQL timeout for pull requests with a lot of activity.
const activityBatchSize = 50

func flagOptions() options {
	o := options{
		endpoint: flagutil.NewStrings(github.DefaultAPIEndpoint),
	}
	flag.StringVar(&o.query, "query", "", "See https://help.github.com/articles/searching-issues-and-pull-requests/")
	flag.DurationVar(&o.updated, "updated", 2*time.Hour, "Filter to issues unmodified for at least this long if set")
	flag.BoolVar(&o.includeArchived, "include-archived", false, "Match archived issues if set")
	flag.BoolVar(&o.includeClosed, "include-closed", false, "Match closed issues if set")
	flag.BoolVar(&o.includeLocked, "include-locked", false, "Match locked issues if set")
	flag.BoolVar(&o.confirm, "confirm", false, "Mutate github if set")
	flag.StringVar(&o.comment, "comment", "", "Append the following comment to matching issues")
	flag.BoolVar(&o.useTemplate, "template", false, templateHelp)
	flag.IntVar(&o.ceiling, "ceiling", 3, "Maximum number of issues to modify, 0 for infinite")
	flag.Var(&o.endpoint, "endpoint", "GitHub's API endpoint")
	flag.StringVar(&o.graphqlEndpoint, "graphql-endpoint", github.DefaultGraphQLEndpoint, "GitHub's GraphQL API Endpoint")
	flag.StringVar(&o.token, "token", "", "Path to github token")
	flag.StringVar(&o.dedupe, "dedupe", dedupeNone, "Skip an issue if an identical comment exists: 'none' disables deduplication, 'latest' checks only the most recent comment, 'any' checks all comments")
	flag.BoolVar(&o.random, "random", false, "Choose random issues to comment on from the query")
	flag.StringVar(&o.ignoreActivityFrom, "ignore-activity-from", "", "Comma-separated logins whose activity does not count towards --updated, e.g. CI bots. When set, --updated is checked against comments, reviews, commits, reopens and label removals by anyone else instead of GitHub's updated timestamp. Only supports pull requests, so --query must contain is:pr. Use with a narrow --query, as the search no longer filters on --updated and GitHub returns at most 1000 results")
	flag.Parse()
	return o
}

type meta struct {
	Number int
	Org    string
	Repo   string
	Issue  github.Issue
}

type options struct {
	ceiling            int
	comment            string
	includeArchived    bool
	includeClosed      bool
	includeLocked      bool
	useTemplate        bool
	query              string
	endpoint           flagutil.Strings
	graphqlEndpoint    string
	token              string
	updated            time.Duration
	confirm            bool
	random             bool
	dedupe             string
	ignoreActivityFrom string
}

func parseHTMLURL(url string) (string, string, int, error) {
	// Example: https://github.com/batterseapower/pinyin-toolkit/issues/132
	re := regexp.MustCompile(`.+/(.+)/(.+)/(issues|pull)/(\d+)$`)
	mat := re.FindStringSubmatch(url)
	if mat == nil {
		return "", "", 0, fmt.Errorf("failed to parse: %s", url)
	}
	n, err := strconv.Atoi(mat[4])
	if err != nil {
		return "", "", 0, err
	}
	return mat[1], mat[2], n, nil
}

func makeQuery(query string, includeArchived, includeClosed, includeLocked bool, minUpdated time.Duration, activityFilter activityFilter) (string, error) {
	// GitHub used to allow \n but changed it at some point to result in no results at all
	query = strings.ReplaceAll(query, "\n", " ")
	parts := []string{query}
	if activityFilter.enabled() && !slices.Contains(strings.Fields(query), "is:pr") {
		return "", errors.New("--ignore-activity-from requires is:pr in the query")
	}
	if !includeArchived {
		if strings.Contains(query, "archived:true") {
			return "", errors.New("archived:true requires --include-archived")
		}
		parts = append(parts, "archived:false")
	} else if strings.Contains(query, "archived:false") {
		return "", errors.New("archived:false conflicts with --include-archived")
	}
	if !includeClosed {
		if strings.Contains(query, "is:closed") {
			return "", errors.New("is:closed requires --include-closed")
		}
		parts = append(parts, "is:open")
	} else if strings.Contains(query, "is:open") {
		return "", errors.New("is:open conflicts with --include-closed")
	}
	if !includeLocked {
		if strings.Contains(query, "is:locked") {
			return "", errors.New("is:locked requires --include-locked")
		}
		parts = append(parts, "is:unlocked")
	} else if strings.Contains(query, "is:unlocked") {
		return "", errors.New("is:unlocked conflicts with --include-locked")
	}
	if minUpdated != 0 {
		latest := time.Now().Add(-minUpdated)
		if activityFilter.enabled() {
			// Bot activity bumps the updated timestamp, so it cannot be used to
			// filter here. Inactivity is checked after the search instead, and
			// a pull request cannot be inactive for longer than it exists.
			parts = append(parts, "created:<="+latest.Format(time.RFC3339))
		} else {
			parts = append(parts, "updated:<="+latest.Format(time.RFC3339))
		}
	}
	return strings.Join(parts, " "), nil
}

type client interface {
	CreateComment(owner, repo string, number int, comment string) error
	FindIssues(query, sort string, asc bool) ([]github.Issue, error)
	ListIssueComments(org, repo string, number int) ([]github.IssueComment, error)
	QueryWithGitHubAppsSupport(ctx context.Context, q interface{}, vars map[string]interface{}, org string) error
}

// activityFilter skips pull requests that had activity within the last
// inactivityWindow, not counting activity by ignoredLogins. The zero value
// disables it.
type activityFilter struct {
	// ignoredLogins holds the normalized logins, see normalizeLogin, whose
	// activity is not counted.
	ignoredLogins sets.Set[string]
	// inactivityWindow is how long a pull request must have had no counted
	// activity to be considered inactive, i.e. --updated.
	inactivityWindow time.Duration
	now              time.Time
}

func newActivityFilter(logins string, inactivityWindow time.Duration, now time.Time) (activityFilter, error) {
	f := activityFilter{ignoredLogins: sets.New[string](), inactivityWindow: inactivityWindow, now: now}
	for _, l := range strings.Split(logins, ",") {
		l = strings.TrimSpace(l)
		if l == "" {
			continue
		}
		// Activity without an author, such as a commit whose author is not
		// linked to a GitHub user, has an empty login and must keep counting.
		n := normalizeLogin(l)
		if n == "" {
			return activityFilter{}, fmt.Errorf("%q is not a valid login", l)
		}
		f.ignoredLogins.Insert(n)
	}
	return f, nil
}

func (f activityFilter) enabled() bool {
	return f.ignoredLogins.Len() > 0
}

// normalizeLogin makes logins comparable across the REST API, which reports
// GitHub Apps as "name[bot]", and the GraphQL API, which reports them as "name".
func normalizeLogin(login string) string {
	return strings.TrimSuffix(github.NormLogin(login), "[bot]")
}

type timelineActor struct {
	Login string
}

type timelineEvent struct {
	Actor     timelineActor
	CreatedAt time.Time
}

// prTimelineItem is an item of a pull request's timeline.
//
// Of the timeline events, only reopens and label removals are counted, as
// people do them from the UI instead of commenting /reopen or
// /remove-lifecycle. Other events such as label additions or force pushes are
// not counted, as GitHub silently leaves out some of them when querying many
// pull requests at once.
type prTimelineItem struct {
	Typename     string `graphql:"__typename"`
	IssueComment struct {
		Author    timelineActor
		CreatedAt time.Time
	} `graphql:"... on IssueComment"`
	PullRequestCommit struct {
		Commit struct {
			CommittedDate time.Time
			Author        struct {
				User timelineActor
			}
		}
	} `graphql:"... on PullRequestCommit"`
	ReopenedEvent  timelineEvent `graphql:"... on ReopenedEvent"`
	UnlabeledEvent timelineEvent `graphql:"... on UnlabeledEvent"`
}

func (i prTimelineItem) asTimelineItem() timelineItem {
	switch i.Typename {
	case "IssueComment":
		return timelineItem{i.IssueComment.Author.Login, i.IssueComment.CreatedAt}
	case "PullRequestCommit":
		return timelineItem{i.PullRequestCommit.Commit.Author.User.Login, i.PullRequestCommit.Commit.CommittedDate}
	case "ReopenedEvent":
		return timelineItem{i.ReopenedEvent.Actor.Login, i.ReopenedEvent.CreatedAt}
	case "UnlabeledEvent":
		return timelineItem{i.UnlabeledEvent.Actor.Login, i.UnlabeledEvent.CreatedAt}
	}
	// Not expected given the queried item types. An unknown login counts as
	// activity, so a pull request is never treated as more inactive than it is.
	return timelineItem{}
}

type prReview struct {
	Author      timelineActor
	SubmittedAt time.Time
}

func (r prReview) asTimelineItem() timelineItem {
	return timelineItem{r.Author.Login, r.SubmittedAt}
}

// prTimeline is the activity on a pull request.
//
// The timeline items are limited to those since $since, the start of the
// --updated window. For commits, GitHub uses the commit date, which a rebase
// updates too.
//
// Reviews are read separately, as a reply in a review thread creates a review
// that GitHub leaves out of timelineItems. reviews cannot be limited by time,
// so the latest ones are read instead.
type prTimeline struct {
	ID            string
	TimelineItems struct {
		PageInfo struct {
			HasNextPage bool
		}
		Nodes []prTimelineItem
	} `graphql:"timelineItems(since: $since, first: 100, itemTypes: [ISSUE_COMMENT, PULL_REQUEST_COMMIT, REOPENED_EVENT, UNLABELED_EVENT])"`
	Reviews struct {
		PageInfo struct {
			HasPreviousPage bool
		}
		Nodes []prReview
	} `graphql:"reviews(last: 100)"`
}

type timelineQueryNode struct {
	PullRequest prTimeline `graphql:"... on PullRequest"`
}

type timelineQuery struct {
	Nodes []timelineQueryNode `graphql:"nodes(ids: $ids)"`
}

// timelineItem is a single piece of activity: who did it and when.
type timelineItem struct {
	login string
	at    time.Time
}

// timeline is the activity on a pull request since the start of the --updated
// window.
type timeline struct {
	id string
	// items holds the activity, truncated if there is more.
	items     []timelineItem
	truncated bool
}

// asTimeline returns the activity on the pull request since since.
func (n timelineQueryNode) asTimeline(since time.Time) timeline {
	pr := n.PullRequest
	t := timeline{id: pr.ID, truncated: pr.TimelineItems.PageInfo.HasNextPage}
	for _, i := range pr.TimelineItems.Nodes {
		t.items = append(t.items, i.asTimelineItem())
	}
	for _, r := range pr.Reviews.Nodes {
		if !r.SubmittedAt.Before(since) {
			t.items = append(t.items, r.asTimelineItem())
		}
	}
	// Reviews are oldest first. If even the oldest one read is within the
	// window, there may be more.
	if reviews := pr.Reviews.Nodes; pr.Reviews.PageInfo.HasPreviousPage && len(reviews) > 0 && !reviews[0].SubmittedAt.Before(since) {
		t.truncated = true
	}
	return t
}

// considersActive returns whether t has activity by anyone but f.ignoredLogins.
func (f activityFilter) considersActive(t timeline) bool {
	for _, i := range t.items {
		if !f.ignoredLogins.Has(normalizeLogin(i.login)) {
			return true
		}
	}
	// Everything read was ignored activity, but there may be more. Consider
	// the pull request active so that it is never treated as more inactive
	// than it is.
	return t.truncated
}

// inactiveIssueIDs returns the node IDs of the pull requests that have had no
// counted activity for at least f.inactivityWindow.
func (f activityFilter) inactiveIssueIDs(c client, issues []github.Issue) (sets.Set[string], error) {
	ids := make([]githubql.ID, 0, len(issues))
	for _, i := range issues {
		ids = append(ids, githubql.ID(i.NodeID))
	}
	since := f.now.Add(-f.inactivityWindow)
	vars := map[string]interface{}{
		"ids":   ids,
		"since": githubql.DateTime{Time: since},
	}
	var q timelineQuery
	if err := c.QueryWithGitHubAppsSupport(context.Background(), &q, vars, ""); err != nil {
		return nil, err
	}
	inactive := sets.New[string]()
	for _, n := range q.Nodes {
		if t := n.asTimeline(since); !f.considersActive(t) {
			inactive.Insert(t.id)
		}
	}
	return inactive, nil
}

// normalizeComment makes comment bodies comparable across GitHub round-trips,
// which can differ in line endings and surrounding whitespace.
func normalizeComment(s string) string {
	return strings.TrimSpace(strings.ReplaceAll(s, "\r\n", "\n"))
}

// hasComment returns true if existing contains comment, only checking the most
// recent comment for --dedupe=latest
func hasComment(existing []github.IssueComment, comment, dedupe string) bool {
	if dedupe == dedupeLatest && len(existing) > 0 {
		existing = existing[len(existing)-1:]
	}
	want := normalizeComment(comment)
	for _, ec := range existing {
		if normalizeComment(ec.Body) == want {
			return true
		}
	}
	return false
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lshortfile)
	o := flagOptions()

	if o.query == "" {
		log.Fatal("empty --query")
	}
	if o.token == "" {
		log.Fatal("empty --token")
	}
	if o.comment == "" {
		log.Fatal("empty --comment")
	}
	if o.dedupe != dedupeNone && o.dedupe != dedupeLatest && o.dedupe != dedupeAny {
		log.Fatalf("invalid --dedupe %q, must be %q, %q or %q", o.dedupe, dedupeNone, dedupeLatest, dedupeAny)
	}
	activityFilter, err := newActivityFilter(o.ignoreActivityFrom, o.updated, time.Now())
	if err != nil {
		log.Fatalf("invalid --ignore-activity-from: %v", err)
	}
	if activityFilter.enabled() && o.updated <= 0 {
		log.Fatal("--ignore-activity-from requires --updated")
	}

	if err := secret.Add(o.token); err != nil {
		log.Fatalf("Error starting secrets agent: %v", err)
	}

	for _, ep := range o.endpoint.Strings() {
		_, err = url.ParseRequestURI(ep)
		if err != nil {
			log.Fatalf("Invalid --endpoint URL %q: %v.", ep, err)
		}
	}

	var c client
	if o.confirm {
		c, err = github.NewClient(secret.GetTokenGenerator(o.token), secret.Censor, o.graphqlEndpoint, o.endpoint.Strings()...)
	} else {
		c, err = github.NewDryRunClient(secret.GetTokenGenerator(o.token), secret.Censor, o.graphqlEndpoint, o.endpoint.Strings()...)
	}
	if err != nil {
		log.Fatalf("Failed to construct GitHub client: %v", err)
	}

	query, err := makeQuery(o.query, o.includeArchived, o.includeClosed, o.includeLocked, o.updated, activityFilter)
	if err != nil {
		log.Fatalf("Bad query %q: %v", o.query, err)
	}
	sort := ""
	asc := false
	if o.updated > 0 {
		sort = "updated"
		asc = true
	}
	commenter := makeCommenter(o.comment, o.useTemplate)
	if err := run(c, query, sort, asc, o.random, commenter, o.ceiling, o.dedupe, activityFilter); err != nil {
		log.Fatalf("Failed run: %v", err)
	}
}

func makeCommenter(comment string, useTemplate bool) func(meta) (string, error) {
	if !useTemplate {
		return func(_ meta) (string, error) {
			return comment, nil
		}
	}
	t := template.Must(template.New("comment").Parse(comment))
	return func(m meta) (string, error) {
		out := bytes.Buffer{}
		err := t.Execute(&out, m)
		return out.String(), err
	}
}

func run(c client, query, sort string, asc, random bool, commenter func(meta) (string, error), ceiling int, dedupe string, activityFilter activityFilter) error {
	log.Printf("Searching: %s", query)
	issues, err := c.FindIssues(query, sort, asc)
	if err != nil {
		return fmt.Errorf("search failed: %w", err)
	}
	problems := []string{}
	log.Printf("Found %d matches", len(issues))
	if random {
		rand.Shuffle(len(issues), func(i, j int) {
			issues[i], issues[j] = issues[j], issues[i]
		})

	}
	acted := 0
	var inactiveIssueIDs sets.Set[string]
	var lookupErr error
	for n, i := range issues {
		if ceiling > 0 && acted == ceiling {
			log.Printf("Stopping at --ceiling=%d of %d results", acted, len(issues))
			break
		}
		if activityFilter.enabled() {
			if n%activityBatchSize == 0 {
				batch := issues[n:min(n+activityBatchSize, len(issues))]
				if inactiveIssueIDs, lookupErr = activityFilter.inactiveIssueIDs(c, batch); lookupErr != nil {
					// Skip the batch rather than stop, so that one failing
					// batch does not keep the rest from being processed.
					msg := fmt.Sprintf("Failed to look up activity of %d pull requests from %s: %v", len(batch), i.HTMLURL, lookupErr)
					log.Print(msg)
					problems = append(problems, msg)
				}
			}
			if !inactiveIssueIDs.Has(i.NodeID) {
				if lookupErr == nil {
					log.Printf("Skipping %s: active within --updated=%s, ignoring activity by --ignore-activity-from", i.HTMLURL, activityFilter.inactivityWindow)
				}
				continue
			}
		}
		log.Printf("Matched %s (%s)", i.HTMLURL, i.Title)
		org, repo, number, err := parseHTMLURL(i.HTMLURL)
		if err != nil {
			msg := fmt.Sprintf("Failed to parse %s: %v", i.HTMLURL, err)
			log.Print(msg)
			problems = append(problems, msg)
		}
		comment, err := commenter(meta{Number: number, Org: org, Repo: repo, Issue: i})
		if err != nil {
			msg := fmt.Sprintf("Failed to create comment for %s/%s#%d: %v", org, repo, number, err)
			log.Print(msg)
			problems = append(problems, msg)
			continue
		}
		if dedupe != dedupeNone {
			existing, err := c.ListIssueComments(org, repo, number)
			if err != nil {
				msg := fmt.Sprintf("Failed to list comments for %s/%s#%d: %v", org, repo, number, err)
				log.Print(msg)
				problems = append(problems, msg)
				continue
			}
			if hasComment(existing, comment, dedupe) {
				log.Printf("Skipping %s: an identical comment already exists (--dedupe=%s)", i.HTMLURL, dedupe)
				continue
			}
		}
		acted++
		if err := c.CreateComment(org, repo, number, comment); err != nil {
			msg := fmt.Sprintf("Failed to apply comment to %s/%s#%d: %v", org, repo, number, err)
			log.Print(msg)
			problems = append(problems, msg)
			continue
		}
		log.Printf("Commented on %s", i.HTMLURL)
	}
	if len(problems) > 0 {
		return fmt.Errorf("encoutered %d failures: %v", len(problems), problems)
	}
	return nil
}
