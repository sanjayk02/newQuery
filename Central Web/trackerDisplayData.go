package repository

import (
	"context"
	"fmt"
	"regexp"
	"strings"
	"time"

	"github.com/PolygonPictures/central30-web/front/entity"
	"go.mongodb.org/mongo-driver/bson"
	"go.mongodb.org/mongo-driver/bson/primitive"
	"go.mongodb.org/mongo-driver/mongo"
	"go.mongodb.org/mongo-driver/mongo/options"
)

type TrackerDisplayReview struct {
	RowIndex       int        `gorm:"column:row_index"`
	Phase          string     `gorm:"column:phase"`
	ApprovalStatus *string    `gorm:"column:approval_status"`
	WorkStatus     *string    `gorm:"column:work_status"`
	Take           *string    `gorm:"column:take"`
	SubmittedAtUTC *time.Time `gorm:"column:submitted_at_utc"`
}

// All requested rows and phases are resolved in one SQL statement. The row
// number preserves separate asset components and avoids name collisions.
func (r *ReviewInfo) ListTrackerDisplayReviews(ctx context.Context, project, root string,
	rows []entity.TrackerDisplayRow, phases []string) ([]TrackerDisplayReview, error) {
	if len(rows) == 0 || len(phases) == 0 {
		return []TrackerDisplayReview{}, nil
	}
	branches := make([]string, 0, len(rows))
	args := make([]interface{}, 0, len(rows)*6+3)
	for index, row := range rows {
		group2, group3 := "", ""
		if root == "shots" {
			group2, group3 = row.Groups[1], row.Groups[2]
		}
		branches = append(branches, "SELECT ? AS row_index, ? AS group_1, ? AS group_2, ? AS group_3, ? AS relation, ? AS component")
		var component interface{}
		if row.Component != nil {
			component = strings.TrimLeft(*row.Component, "_")
		}
		args = append(args, index, row.Groups[0], group2, group3, row.Relation, component)
	}
	join := "ri.group_1 = requested.group_1 AND ri.relation = requested.relation"
	if root == "shots" {
		join += " AND ri.group_2 = requested.group_2 AND ri.group_3 = requested.group_3"
	} else {
		join += " AND (requested.component IS NULL OR TRIM(LEADING '_' FROM COALESCE(ri.component, '')) = requested.component)"
	}
	query := `WITH requested AS (` + strings.Join(branches, " UNION ALL ") + `), latest AS (
		SELECT requested.row_index, LOWER(ri.phase) AS phase, ri.approval_status, ri.work_status,
		RIGHT(ri.take, 4) AS take, ri.submitted_at_utc,
		ROW_NUMBER() OVER (PARTITION BY requested.row_index, LOWER(ri.phase)
			ORDER BY ri.modified_at_utc DESC, ri.id DESC) AS rn
		FROM requested JOIN t_review_info ri ON ` + join + `
		WHERE ri.project = ? AND ri.root = ? AND ri.deleted = 0 AND LOWER(ri.phase) IN ?
	)
	SELECT row_index, phase, approval_status, work_status, take, submitted_at_utc FROM latest WHERE rn = 1`
	args = append(args, project, root, phases)
	var result []TrackerDisplayReview
	if err := r.db.WithContext(ctx).Raw(query, args...).Scan(&result).Error; err != nil {
		return nil, fmt.Errorf("load tracker review data: %w", err)
	}
	return result, nil
}

type TrackerDisplayComponent struct {
	Groups         []string  `bson:"groups"`
	Relation       string    `bson:"relation"`
	Phase          string    `bson:"phase"`
	Component      string    `bson:"component"`
	SubmittedAtUTC time.Time `bson:"submitted_at_utc"`
}

// ListTrackerDisplayComponents uses one aggregation for all visible rows and
// only selected phase/component pairs. No Mongo request is made when optional
// component columns are hidden (the default display).
func (r *PublishOperationInfo) ListTrackerDisplayComponents(ctx context.Context, project, root string,
	rows []entity.TrackerDisplayRow, columns []entity.TrackerDisplayColumn) ([]TrackerDisplayComponent, error) {
	if len(rows) == 0 || len(columns) == 0 {
		return []TrackerDisplayComponent{}, nil
	}
	rowFilters := make(bson.A, 0, len(rows))
	for _, row := range rows {
		filter := bson.M{"relation": row.Relation}
		for index, group := range row.Groups {
			filter[fmt.Sprintf("groups.%d", index)] = group
		}
		rowFilters = append(rowFilters, filter)
	}
	componentFilters := make(bson.A, 0, len(columns))
	for _, column := range columns {
		componentFilters = append(componentFilters, bson.M{
			"component": column.Component,
			"phase":     primitive.Regex{Pattern: "^" + regexp.QuoteMeta(column.Phase) + "$", Options: "i"},
		})
	}
	groupLength := 1
	if root == "shots" {
		groupLength = 3
	}
	pipeline := mongo.Pipeline{
		bson.D{{Key: "$match", Value: bson.M{
			"_central.project": project, "root": root,
			"$and": bson.A{bson.M{"$or": rowFilters}, bson.M{"$or": componentFilters}},
		}}},
		bson.D{{Key: "$group", Value: bson.M{
			"_id": bson.M{
				"groups": bson.M{"$slice": bson.A{"$groups", groupLength}}, "relation": "$relation",
				"phase": bson.M{"$toLower": "$phase"}, "component": "$component",
			},
			"submitted_at_utc": bson.M{"$max": "$submitted_at_utc"},
		}}},
		bson.D{{Key: "$project", Value: bson.M{
			"_id": 0, "groups": "$_id.groups", "relation": "$_id.relation", "phase": "$_id.phase",
			"component": "$_id.component", "submitted_at_utc": 1,
		}}},
	}
	cursor, err := r.db.Collection("pc_publishOperationInfo").Aggregate(ctx, pipeline)
	if err != nil {
		return nil, err
	}
	defer cursor.Close(ctx)
	var result []TrackerDisplayComponent
	if err := cursor.All(ctx, &result); err != nil {
		return nil, err
	}
	return result, nil
}

// Retrieve only assignment fields used by the requested columns and only
// entities matching the displayed rows.
func (r *Tracker) ListTrackerDisplayAssignments(ctx context.Context, project, root string,
	groups, fields []string) ([]entity.TrackerEntity, error) {
	if len(groups) == 0 || len(fields) == 0 {
		return []entity.TrackerEntity{}, nil
	}
	patterns := make(bson.A, 0, len(groups))
	for _, group := range groups {
		patterns = append(patterns, primitive.Regex{Pattern: "^" + regexp.QuoteMeta(group) + "$", Options: "i"})
	}
	projection := bson.M{"group": 1, "_id": 0}
	for _, field := range fields {
		projection["data."+field] = 1
	}
	cursor, err := r.db.Collection(entity.ColTrackerEntities).Find(ctx, bson.M{
		"project": project, "root": root, "deleted": "0", "group": bson.M{"$in": patterns},
	}, options.Find().SetProjection(projection).SetSort(bson.D{{Key: "modified_at_utc", Value: -1}, {Key: "_id", Value: -1}}))
	if err != nil {
		return nil, err
	}
	defer cursor.Close(ctx)
	var result []entity.TrackerEntity
	if err := cursor.All(ctx, &result); err != nil {
		return nil, err
	}
	return result, nil
}

// ListTrackerDisplayRowIDs performs identity-only pagination. Phase/column
// visibility does not change which rows belong to the project.
func (r *ReviewInfo) ListTrackerDisplayRowIDs(ctx context.Context, project, root string,
	page, perPage int, direction string) ([]entity.TrackerDisplayRow, int64, error) {
	identityFields := "group_1, COALESCE(group_2, '') AS group_2, COALESCE(group_3, '') AS group_3, relation, '' AS component"
	where := "project = ? AND root = ? AND deleted = 0 AND group_1 <> '' AND relation <> ''"
	if root == "assets" {
		identityFields = "group_1, relation"
	} else {
		where += " AND group_2 <> '' AND group_3 <> ''"
	}
	identities := "SELECT DISTINCT " + identityFields + " FROM t_review_info WHERE " + where
	var total int64
	if err := r.db.WithContext(ctx).Raw("SELECT COUNT(*) FROM ("+identities+") AS row_ids", project, root).Scan(&total).Error; err != nil {
		return nil, 0, err
	}
	if direction != "DESC" {
		direction = "ASC"
	}
	// Direction is restricted to fixed SQL literals. All row identifiers are
	// returned from the requested project and never interpolated into SQL.
	query := identities + " ORDER BY group_1 " + direction + ", group_2 " + direction + ", group_3 " + direction + ", relation, component LIMIT ? OFFSET ?"
	args := []interface{}{project, root, perPage, (page - 1) * perPage}
	if root == "assets" {
		// Assets are paged by name and relation. Resolve the latest component
		// for each page row so phase values still target the correct submission.
		order := "LOWER(group_1) " + direction + ", LOWER(relation) ASC, group_1, relation"
		query = "WITH page_rows AS (" + identities + " ORDER BY " + order + ` LIMIT ? OFFSET ?)
			SELECT page_rows.group_1, page_rows.relation, COALESCE((
				SELECT ri.component FROM t_review_info AS ri
				WHERE ri.project = ? AND ri.root = ? AND ri.deleted = 0
					AND ri.group_1 = page_rows.group_1 AND ri.relation = page_rows.relation
				ORDER BY ri.modified_at_utc DESC, ri.id DESC LIMIT 1
			), '') AS component
			FROM page_rows ORDER BY ` + order
		args = append(args, project, root)
	}
	var records []struct {
		Group1    string `gorm:"column:group_1"`
		Group2    string `gorm:"column:group_2"`
		Group3    string `gorm:"column:group_3"`
		Relation  string
		Component string
	}
	if err := r.db.WithContext(ctx).Raw(query, args...).Scan(&records).Error; err != nil {
		return nil, 0, err
	}
	rows := make([]entity.TrackerDisplayRow, 0, len(records))
	for _, record := range records {
		groups := []string{record.Group1}
		if root == "shots" {
			groups = append(groups, record.Group2, record.Group3)
		}
		row := entity.TrackerDisplayRow{Groups: groups, Relation: record.Relation}
		if root == "assets" {
			component := strings.TrimLeft(record.Component, "_")
			row.Component = &component
		}
		rows = append(rows, row)
	}
	return rows, total, nil
}
