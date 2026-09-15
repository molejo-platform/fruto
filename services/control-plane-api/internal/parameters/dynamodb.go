package parameters

import (
	"context"
	"errors"
	"strconv"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb"
	"github.com/aws/aws-sdk-go-v2/service/dynamodb/types"
	"github.com/aws/smithy-go"
)

type dynamoDBClient interface {
	TransactWriteItems(context.Context, *dynamodb.TransactWriteItemsInput, ...func(*dynamodb.Options)) (*dynamodb.TransactWriteItemsOutput, error)
	GetItem(context.Context, *dynamodb.GetItemInput, ...func(*dynamodb.Options)) (*dynamodb.GetItemOutput, error)
	Query(context.Context, *dynamodb.QueryInput, ...func(*dynamodb.Options)) (*dynamodb.QueryOutput, error)
	BatchWriteItem(context.Context, *dynamodb.BatchWriteItemInput, ...func(*dynamodb.Options)) (*dynamodb.BatchWriteItemOutput, error)
}

// DynamoDB stores immutable secret versions plus one conditional current-version row.
type DynamoDB struct {
	table  string
	client dynamoDBClient
}

func NewDynamoDB(table string, client dynamoDBClient) (*DynamoDB, error) {
	if table == "" || client == nil {
		return nil, errors.New("DynamoDB secret table and client are required")
	}
	return &DynamoDB{table: table, client: client}, nil
}

func (s *DynamoDB) Put(ctx context.Context, reference, value string, expectedVersion int64) (int64, error) {
	if reference == "" || expectedVersion < 0 {
		return 0, ErrConflict
	}
	next := expectedVersion + 1
	metaKey := key(reference, 0)
	var current types.TransactWriteItem
	if expectedVersion == 0 {
		current.Put = &types.Put{
			TableName: aws.String(s.table), Item: map[string]types.AttributeValue{
				"reference":       &types.AttributeValueMemberS{Value: reference},
				"version":         &types.AttributeValueMemberN{Value: "0"},
				"current_version": &types.AttributeValueMemberN{Value: strconv.FormatInt(next, 10)},
			}, ConditionExpression: aws.String("attribute_not_exists(#reference)"),
			ExpressionAttributeNames: map[string]string{"#reference": "reference"},
		}
	} else {
		current.Update = &types.Update{
			TableName: aws.String(s.table), Key: metaKey,
			UpdateExpression:    aws.String("SET current_version = :next"),
			ConditionExpression: aws.String("current_version = :expected"),
			ExpressionAttributeValues: map[string]types.AttributeValue{
				":next":     &types.AttributeValueMemberN{Value: strconv.FormatInt(next, 10)},
				":expected": &types.AttributeValueMemberN{Value: strconv.FormatInt(expectedVersion, 10)},
			},
		}
	}
	_, err := s.client.TransactWriteItems(ctx, &dynamodb.TransactWriteItemsInput{
		TransactItems: []types.TransactWriteItem{current, {Put: &types.Put{
			TableName: aws.String(s.table),
			Item: map[string]types.AttributeValue{
				"reference": &types.AttributeValueMemberS{Value: reference},
				"version":   &types.AttributeValueMemberN{Value: strconv.FormatInt(next, 10)},
				"value":     &types.AttributeValueMemberS{Value: value},
			}, ConditionExpression: aws.String("attribute_not_exists(#reference)"),
			ExpressionAttributeNames: map[string]string{"#reference": "reference"},
		}}},
	})
	if err != nil {
		var apiError smithy.APIError
		if errors.As(err, &apiError) && (apiError.ErrorCode() == "TransactionCanceledException" || apiError.ErrorCode() == "ConditionalCheckFailedException") {
			return 0, ErrConflict
		}
		return 0, ErrUnavailable
	}
	return next, nil
}

func (s *DynamoDB) Get(ctx context.Context, reference string, version int64) (string, error) {
	output, err := s.client.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: aws.String(s.table), Key: key(reference, version), ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		return "", ErrUnavailable
	}
	value, ok := output.Item["value"].(*types.AttributeValueMemberS)
	if !ok {
		return "", ErrUnavailable
	}
	return value.Value, nil
}

func (s *DynamoDB) CurrentVersion(ctx context.Context, reference string) (int64, error) {
	output, err := s.client.GetItem(ctx, &dynamodb.GetItemInput{
		TableName: aws.String(s.table), Key: key(reference, 0), ConsistentRead: aws.Bool(true),
	})
	if err != nil {
		return 0, ErrUnavailable
	}
	value, ok := output.Item["current_version"].(*types.AttributeValueMemberN)
	if !ok {
		return 0, nil
	}
	version, err := strconv.ParseInt(value.Value, 10, 64)
	if err != nil || version < 1 {
		return 0, ErrUnavailable
	}
	return version, nil
}

func (s *DynamoDB) Delete(ctx context.Context, reference string) error {
	output, err := s.client.Query(ctx, &dynamodb.QueryInput{
		TableName: aws.String(s.table), KeyConditionExpression: aws.String("#reference = :reference"),
		ExpressionAttributeNames:  map[string]string{"#reference": "reference", "#version": "version"},
		ExpressionAttributeValues: map[string]types.AttributeValue{":reference": &types.AttributeValueMemberS{Value: reference}},
		ProjectionExpression:      aws.String("#reference, #version"),
	})
	if err != nil {
		return ErrUnavailable
	}
	for start := 0; start < len(output.Items); start += 25 {
		end := min(start+25, len(output.Items))
		requests := make([]types.WriteRequest, 0, end-start)
		for _, item := range output.Items[start:end] {
			requests = append(requests, types.WriteRequest{DeleteRequest: &types.DeleteRequest{Key: item}})
		}
		result, writeErr := s.client.BatchWriteItem(ctx, &dynamodb.BatchWriteItemInput{RequestItems: map[string][]types.WriteRequest{s.table: requests}})
		if writeErr != nil || len(result.UnprocessedItems) != 0 {
			return ErrUnavailable
		}
	}
	return nil
}

func key(reference string, version int64) map[string]types.AttributeValue {
	return map[string]types.AttributeValue{
		"reference": &types.AttributeValueMemberS{Value: reference},
		"version":   &types.AttributeValueMemberN{Value: strconv.FormatInt(version, 10)},
	}
}
